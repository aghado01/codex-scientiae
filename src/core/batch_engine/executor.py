"""One child in its own process group (plus a Windows Job Object) under a monotonic deadline."""

from __future__ import annotations

import ctypes
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .capture import Capture, finish_capture, popen_streams

if sys.platform != "win32":
    import resource

_POLL_SECONDS = 0.1
_CREATE_SUSPENDED = 0x00000004
_PROCESS_SUSPEND_RESUME = 0x0800
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_TIME_UNITS_PER_SECOND = 10_000_000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
CLEANUP_FAILURES = frozenset({"reap_timeout", "kill_process"})


@dataclass(frozen=True)
class ResourceUsage:
    """CPU seconds and process count for a child; ``scope`` names what the totals cover."""

    scope: str
    user_seconds: float
    kernel_seconds: float
    processes: int | None = None

    def fields(self, elapsed_seconds: float) -> dict[str, object]:
        """Return evidence fields, with CPU seconds consumed per elapsed second."""
        cpu = self.user_seconds + self.kernel_seconds
        return {
            "scope": self.scope, "cpu_seconds": round(cpu, 3), "user_seconds": round(self.user_seconds, 3),
            "kernel_seconds": round(self.kernel_seconds, 3), "processes": self.processes,
            "cpu_per_elapsed": round(cpu / elapsed_seconds, 3) if elapsed_seconds > 0 else None,
        }


@dataclass(frozen=True)
class Execution:
    """Terminal facts for one child; ``returncode`` is ``None`` when the child was not reaped."""

    returncode: int | None
    trigger: str
    elapsed_seconds: float
    actions: tuple[str, ...] = ()
    containment: str = "process_group"
    resources: ResourceUsage | None = None
    capture: Mapping[str, object] | None = None

    @property
    def cleanup_failed(self) -> bool:
        """Return whether a stop or sweep could not confirm that its processes ended."""
        return not CLEANUP_FAILURES.isdisjoint(self.actions)


class _JobBasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _JobBasicAccounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


class _WindowsJob:
    """Kernel-enforced descendant containment for a Windows child."""

    def __init__(self, handle: int) -> None:
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._handle: int | None = handle

    @classmethod
    def attach(cls, process: subprocess.Popen[bytes]) -> _WindowsJob | None:
        if sys.platform != "win32":
            return None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return None
        limits = _JobExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        # Popen keeps the child's handle open, so its pid cannot be reused here.
        child = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, process.pid)
        ok = (
            bool(child)
            and bool(kernel32.SetInformationJobObject(
                handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits), ctypes.sizeof(limits),
            ))
            and bool(kernel32.AssignProcessToJobObject(handle, child))
        )
        if child:
            kernel32.CloseHandle(child)
        if not ok:
            kernel32.CloseHandle(handle)
            return None
        return cls(int(handle))

    def active_processes(self) -> int | None:
        """Return the job's live process count, or ``None`` when it cannot be established."""
        if self._handle is None:
            return 0
        info = self._accounting()
        return None if info is None else int(info.ActiveProcesses)

    def usage(self) -> ResourceUsage | None:
        """Return totals for every process that joined the job, or ``None`` when unavailable."""
        info = self._accounting()
        if info is None:
            return None
        return ResourceUsage(
            "job_object", info.TotalUserTime / _JOB_TIME_UNITS_PER_SECOND,
            info.TotalKernelTime / _JOB_TIME_UNITS_PER_SECOND, int(info.TotalProcesses),
        )

    def _accounting(self) -> _JobBasicAccounting | None:
        if self._handle is None:
            return None
        self._kernel32.QueryInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
        ]
        self._kernel32.QueryInformationJobObject.restype = ctypes.c_int
        info = _JobBasicAccounting()
        if not self._kernel32.QueryInformationJobObject(
            ctypes.c_void_p(self._handle), _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
            ctypes.byref(info), ctypes.sizeof(info), None,
        ):
            return None
        return info

    def wait_empty(self, seconds: float) -> bool:
        """Return True only when the job is observed empty; unknown counts are not empty."""
        limit = time.monotonic() + max(0.0, seconds)
        while self.active_processes() != 0:
            if time.monotonic() >= limit:
                return False
            time.sleep(min(0.02, max(0.0, limit - time.monotonic())))
        return True

    def terminate(self, reap_seconds: float) -> bool:
        if self._handle is None:
            return False
        self._kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self._kernel32.TerminateJobObject.restype = ctypes.c_int
        killed = bool(self._kernel32.TerminateJobObject(ctypes.c_void_p(self._handle), 1))
        return killed and self.wait_empty(reap_seconds)

    def sweep(self, reap_seconds: float) -> tuple[str, ...]:
        """Terminate members left after the leader exited and report what was observed."""
        remaining = self.active_processes()
        if remaining == 0:
            return ()
        if not self.terminate(reap_seconds):
            return ("reap_timeout",)
        return ("descendants_terminated" if remaining is not None else "descendants_unknown",)

    def close(self, reap_seconds: float) -> None:
        if self._handle is None:
            return
        try:
            if self.active_processes() != 0:
                self.terminate(reap_seconds)
        finally:
            self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            self._kernel32.CloseHandle.restype = ctypes.c_int
            self._kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = None


def run_child(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float,
    grace_seconds: float,
    reap_seconds: float,
    on_interrupted: Callable[[tuple[str, ...]], None] | None = None,
    cancel: threading.Event | None = None,
    capture: Capture | None = None,
) -> Execution:
    """Run ``command`` until it exits, its deadline passes, or ``cancel`` is set.

    Consoles are inherited unless ``capture`` sends output to files. The child starts a
    new session on POSIX and a new process group on Windows, so terminal interrupts reach
    only the controller. On Windows it starts suspended and joins a kill-on-close Job
    Object before running, so no descendant starts outside the job; a host that rejects
    the job leaves it under ``process_group``, where descendant cleanup is best effort. On
    the deadline, ``cancel``, or a caller interruption the group is signalled, escalated
    after ``grace_seconds``, and the child and its job reaped within ``reap_seconds``;
    interruptions are re-raised afterwards, and ``cancel`` returns trigger ``cancelled``.
    Job members still alive after a normal exit are terminated and reported in ``actions``.
    An exit observed at the deadline check wins over the deadline. ``on_interrupted``
    receives the termination actions before an interruption is re-raised. ``resources`` is
    read after the stop or sweep; it is evidence only and ``None`` when unavailable.
    """
    for name, value in (("timeout", timeout_seconds), ("grace", grace_seconds), ("reap", reap_seconds)):
        if not valid_limit(value):
            raise ValueError(f"{name} must be a positive finite number of seconds")
    started = time.monotonic()
    deadline = started + timeout_seconds
    slot = _enter_child()
    children_before = _reaped_children_cpu()
    job: _WindowsJob | None = None
    try:
        with popen_streams(capture) as streams:
            process, job = open_child(command, cwd=cwd, env=env, **streams)
        containment = "job_object" if job is not None else "process_group"

        def finished(returncode: int | None, trigger: str, actions: tuple[str, ...]) -> Execution:
            # A process-wide POSIX total cannot be split between children that overlapped.
            before = None if slot.overlapped else children_before
            return Execution(returncode, trigger, time.monotonic() - started, actions, containment,
                             _resource_usage(job, returncode, before))

        try:
            resume_child(process)
            while (code := _wait(process, min(_POLL_SECONDS, deadline - time.monotonic()))) is None:
                if cancel is not None and cancel.is_set():
                    actions = _stop(process, grace_seconds, reap_seconds, job=job)
                    execution = finished(process.returncode, "cancelled", actions)
                    break
                if time.monotonic() >= deadline:
                    actions = _stop(process, grace_seconds, reap_seconds, job=job)
                    execution = finished(process.returncode, "deadline", actions)
                    break
            else:
                swept = job.sweep(reap_seconds) if job is not None else ()
                execution = finished(code, "exit", swept)
        except BaseException:
            stopped = _stop(process, grace_seconds, reap_seconds, job=job)
            if on_interrupted is not None:
                on_interrupted(stopped)
            raise
    finally:
        if job is not None:
            job.close(reap_seconds)
        _leave_child(slot)
    return replace(execution, capture=finish_capture(capture)) if capture is not None else execution


def valid_limit(value: object) -> bool:
    """Return whether ``value`` is a positive finite number of seconds."""
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and value > 0)


def open_child(
    command: Sequence[str], *, cwd: Path, env: Mapping[str, str], **streams: Any,
) -> tuple[subprocess.Popen[bytes], _WindowsJob | None]:
    """Create a child in its own process group and, on Windows, suspended inside its job. ``resume_child`` starts it."""
    suspended = _CREATE_SUSPENDED if sys.platform == "win32" else 0
    process = subprocess.Popen(
        list(command), cwd=cwd, env=dict(env), start_new_session=sys.platform != "win32",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | suspended, **streams,
    )
    return process, _WindowsJob.attach(process)


def stop_child(
    process: subprocess.Popen[bytes], grace_seconds: float, reap_seconds: float, *, job: _WindowsJob | None = None,
) -> tuple[str, ...]:
    """Signal a child's group, escalate after the grace period, and reap the child and its job."""
    return _stop(process, grace_seconds, reap_seconds, job=job)


def resume_child(process: subprocess.Popen[bytes]) -> None:
    """Start a child created suspended, once its job is in place."""
    if sys.platform != "win32":
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    # Popen keeps the child's handle open, so its pid cannot be reused here.
    handle = kernel32.OpenProcess(_PROCESS_SUSPEND_RESUME, 0, process.pid)
    if not handle:
        raise OSError(ctypes.get_last_error(), "could not open the suspended child")
    try:
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        status = ntdll.NtResumeProcess(handle)
    finally:
        kernel32.CloseHandle(handle)
    if status != 0:
        raise OSError(f"could not resume the child: NTSTATUS {status & 0xFFFFFFFF:#x}")


class _ChildSlot:
    """One running child, marked when another ran at the same time."""

    overlapped = False


_children_lock = threading.Lock()
_children: list[_ChildSlot] = []


def _enter_child() -> _ChildSlot:
    slot = _ChildSlot()
    with _children_lock:
        for other in _children:
            other.overlapped = slot.overlapped = True
        _children.append(slot)
    return slot


def _leave_child(slot: _ChildSlot) -> None:
    with _children_lock:
        _children.remove(slot)


def _reaped_children_cpu() -> tuple[float, float] | None:
    """Return user and kernel CPU seconds of every child this process has reaped, on POSIX."""
    if sys.platform != "win32":
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        return usage.ru_utime, usage.ru_stime
    return None


def _resource_usage(
    job: _WindowsJob | None, returncode: int | None, children_before: tuple[float, float] | None,
) -> ResourceUsage | None:
    """Read job totals, or the reaped-children delta, which misses descendants nobody reaped."""
    if job is not None:
        return job.usage()
    children_after = _reaped_children_cpu()
    if returncode is None or children_before is None or children_after is None:
        return None
    return ResourceUsage("reaped_children", children_after[0] - children_before[0],
                         children_after[1] - children_before[1])


def _wait(process: subprocess.Popen[bytes], seconds: float) -> int | None:
    """Wait in short slices so a caller interruption is handled promptly."""
    limit = time.monotonic() + max(0.0, seconds)
    while True:
        try:
            return process.wait(timeout=min(_POLL_SECONDS, max(0.0, limit - time.monotonic())))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= limit:
                return process.poll()


def _stop(
    process: subprocess.Popen[bytes],
    grace: float,
    reap: float,
    *,
    job: _WindowsJob | None = None,
) -> tuple[str, ...]:
    """Signal the group, escalate after the grace period, and reap the child and job."""
    actions: list[str] = []
    try:
        if process.poll() is None:
            grace_started = time.monotonic()
            actions.append(_signal(process, force=False, timeout=reap, job=job))
            if actions[-1] != "break_failed":
                _wait(process, grace)
                if job is not None and process.poll() is not None:
                    job.wait_empty(max(0.0, grace - (time.monotonic() - grace_started)))
    finally:
        # A POSIX group or Windows job can outlive its leader, so remaining members are killed.
        needs_force = (
            process.poll() is None
            or sys.platform != "win32"
            or (job is not None and job.active_processes() != 0)
        )
        if needs_force:
            actions.append(_signal(process, force=True, timeout=reap, job=job))
        if _wait(process, reap) is None or (job is not None and not job.wait_empty(reap)):
            actions.append("reap_timeout")
    return tuple(action for action in actions if action)


def _signal(
    process: subprocess.Popen[bytes],
    *,
    force: bool,
    timeout: float,
    job: _WindowsJob | None = None,
) -> str:
    if sys.platform != "win32":
        try:
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            return ""
        return "kill_group" if force else "terminate_group"
    if not force:
        try:
            os.kill(process.pid, signal.CTRL_BREAK_EVENT)
        except OSError:
            return "break_failed"
        return "break_group"
    if job is not None and job.terminate(timeout):
        return "kill_tree"
    system_root = os.environ.get("SystemRoot")
    taskkill = str(Path(system_root, "System32", "taskkill.exe")) if system_root else "taskkill"
    try:
        killed = subprocess.run([taskkill, "/T", "/F", "/PID", str(process.pid)],
                                capture_output=True, timeout=timeout, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        killed = False
    if killed:
        return "kill_tree"
    process.kill()
    return "kill_process"
