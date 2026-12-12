"""Long-lived worker processes that run jobs one at a time.

Workers pay their startup once, so caches and imports survive between jobs, and ``jobs_per_worker``
recycles them. A job is never a process boundary for the queue: it still has its own deadline and
result. A hung or crashed job loses only that job: its worker is stopped, with its descendants, and
the next job gets a replacement. At most ``max_workers`` workers live at once; an idle worker for
another environment is retired to make room.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .batch_queue import Outcome
from .capture import Capture, finish_capture
from .executor import Execution, ResourceUsage, open_child, resume_child, stop_child
from .plan import Job, JobContext

WORKER_SCRIPT = Path(__file__).with_name("pool_worker.py")
_POLL_SECONDS = 0.05
_EXIT_SETTLE_SECONDS = 1.0
_COPY_BYTES = 1024 * 1024
_EXPIRED, _CANCELLED, _EXITED = "expired", "cancelled", "exited"


@dataclass(frozen=True)
class WorkerSpec:
    """How to start a worker. Workers with equal specs are interchangeable."""

    interpreter: str
    entry: str
    cwd: Path
    env: Mapping[str, str]
    log_dir: Path
    python_path: tuple[str, ...] = ()
    jobs_per_worker: int | None = None
    startup_seconds: float = 120.0
    grace_seconds: float = 5.0
    reap_seconds: float = 30.0

    @property
    def key(self) -> tuple[object, ...]:
        return self.interpreter, self.entry, str(self.cwd), self.python_path


@dataclass(frozen=True)
class PoolResult:
    """One job's result: what its function returned, or why it has none.

    ``execution.trigger`` is ``exit``, ``deadline``, ``cancelled``, or ``crashed``. ``error`` names a
    worker that would not start, a crash, or an exception from the job's function.
    """

    execution: Execution
    value: object = None
    error: str | None = None
    worker_pid: int | None = None
    reused: bool = False


class WorkerPool:
    """Workers shared by jobs on the queue's threads. Close it when the batch ends."""

    def __init__(self, *, max_workers: int = 1) -> None:
        self.max_workers = max_workers
        self._lock = threading.Lock()
        self._idle: list[_Worker] = []
        self._live: set[_Worker] = set()
        self._reserved = 0
        self._started = 0

    @property
    def workers_started(self) -> int:
        return self._started

    def run(
        self, spec: WorkerSpec, payload: object, *, timeout_seconds: float, cancel: threading.Event | None = None,
        capture: Capture | None = None,
    ) -> PoolResult:
        """Run one job on a worker for ``spec``, stopping it on the deadline or ``cancel``."""
        started = time.monotonic()
        try:
            worker, reused = self._acquire(spec)
        except _StartFailed as failure:
            execution = Execution(None, "crashed", time.monotonic() - started)
            return PoolResult(execution, error=str(failure))
        result = worker.run(payload, timeout_seconds, cancel, started, capture)
        if worker.alive and result.execution.trigger == "exit":
            self._release(worker, spec)
        else:
            self._forget(worker)
        return replace(result, worker_pid=worker.pid, reused=reused)

    def close(self) -> None:
        """Stop every worker, politely where possible."""
        with self._lock:
            workers, self._idle, self._live = list(self._live), [], set()
        for worker in workers:
            worker.shutdown()

    def _acquire(self, spec: WorkerSpec) -> tuple[_Worker, bool]:
        retired: _Worker | None = None
        with self._lock:
            for worker in self._idle:
                if worker.spec.key == spec.key:
                    self._idle.remove(worker)
                    return worker, True
            if len(self._live) + self._reserved >= self.max_workers and self._idle:
                retired = self._idle.pop(0)
                self._live.discard(retired)
            self._reserved += 1
            self._started += 1
            number = self._started
        if retired is not None:
            retired.shutdown()
        try:
            worker = _Worker(spec, number)
        finally:
            with self._lock:
                self._reserved -= 1
        with self._lock:
            self._live.add(worker)
        return worker, False

    def _release(self, worker: _Worker, spec: WorkerSpec) -> None:
        if spec.jobs_per_worker is not None and worker.jobs_done >= spec.jobs_per_worker:
            self._forget(worker)
            worker.shutdown()
            return
        with self._lock:
            self._idle.append(worker)

    def _forget(self, worker: _Worker) -> None:
        with self._lock:
            self._live.discard(worker)


def pooled_job(
    job_id: str, pool: WorkerPool, spec: WorkerSpec, payload: object, *, timeout_seconds: float,
    capture: Capture | None = None, estimated_cost: float = 1.0, locks: tuple[str, ...] = (), exclusive: bool = False,
    metadata: Mapping[str, object] | None = None,
) -> Job:
    """Plan a job for a pooled worker. Its ``PoolResult`` is the value, whatever its state."""

    def work(context: JobContext) -> Outcome:
        result = pool.run(spec, payload, timeout_seconds=timeout_seconds, cancel=context.cancel, capture=capture)
        trigger = result.execution.trigger
        if trigger == "deadline":
            return Outcome("timed_out", result, f"deadline of {timeout_seconds:g} s exceeded")
        if trigger == "cancelled":
            return Outcome("cancelled", result, "cancelled with the batch")
        if result.error is not None:
            return Outcome("failed", result, result.error)
        return Outcome("succeeded", result)

    writes = () if capture is None else tuple(path for path in (capture.stdout, capture.stderr) if path is not None)
    return Job(job_id, work, estimated_cost=estimated_cost, writes=writes, locks=locks, exclusive=exclusive,
               metadata=metadata or {})


class _StartFailed(RuntimeError):
    """A worker exited or stalled before it could accept work."""


class _Worker:
    def __init__(self, spec: WorkerSpec, number: int) -> None:
        self.spec = spec
        self.jobs_done = 0
        self.pid: int | None = None
        spec.log_dir.mkdir(parents=True, exist_ok=True)
        self.log = spec.log_dir / f"worker-{number}.log"
        command = [spec.interpreter, str(WORKER_SCRIPT), "--entry", spec.entry, "--log", str(self.log)]
        for path in spec.python_path:
            command.extend(["--path", path])
        environment = dict(spec.env)
        environment.setdefault("PYTHONIOENCODING", "utf-8")
        try:
            with self.log.open("ab") as log:
                self.process, self.job = open_child(command, cwd=spec.cwd, env=environment, stdin=subprocess.PIPE,
                                                    stdout=subprocess.PIPE, stderr=log)
        except OSError as error:
            raise _StartFailed(f"could not start a worker: {error}") from error
        self._replies: queue.Queue[bytes | None] = queue.Queue()
        self._reader = threading.Thread(target=self._read, name=f"pool-worker-{number}", daemon=True)
        self._reader.start()
        self.containment = "job_object" if self.job is not None else "process_group"
        try:
            resume_child(self.process)
        except OSError as error:
            self._halt()
            raise _StartFailed(f"could not start a worker: {error}") from error
        reply = self._next(time.monotonic() + spec.startup_seconds, None)
        if not isinstance(reply, dict) or reply.get("type") != "ready":
            detail = reply.get("error") if isinstance(reply, dict) else f"worker did not start: {reply}"
            self._halt()
            raise _StartFailed(str(detail))
        self.pid = int(reply["pid"])

    @property
    def alive(self) -> bool:
        return self.process.poll() is None

    def run(
        self, payload: object, timeout_seconds: float, cancel: threading.Event | None, started: float,
        capture: Capture | None,
    ) -> PoolResult:
        offset = self._log_size()
        before = self.job.usage() if self.job is not None else None
        job_started = time.monotonic()
        self.jobs_done += 1
        try:
            assert self.process.stdin is not None
            self.process.stdin.write(json.dumps({"type": "job", "id": self.jobs_done, "payload": payload}).encode() + b"\n")
            self.process.stdin.flush()
        except OSError:
            pass  # A worker that died is reported by the wait below.
        reply = self._next(job_started + timeout_seconds, cancel)
        actions: tuple[str, ...] = ()
        if reply in (_EXPIRED, _CANCELLED):
            actions = stop_child(self.process, self.spec.grace_seconds, self.spec.reap_seconds, job=self.job)
        resources = _usage_since(before, self.job.usage() if self.job is not None else None)
        if reply is _EXITED:
            self._halt()
        elapsed = time.monotonic() - job_started
        captured = self._capture(capture, offset)
        if reply is _EXPIRED or reply is _CANCELLED:
            self._halt()
            trigger = "deadline" if reply is _EXPIRED else "cancelled"
            return PoolResult(Execution(self.process.returncode, trigger, elapsed, actions, self.containment, resources, captured))
        if reply is _EXITED:
            code = self.process.returncode
            execution = Execution(code, "crashed", elapsed, (), self.containment, resources, captured)
            return PoolResult(execution, error=f"worker exited with code {code}")
        assert isinstance(reply, dict)
        execution = Execution(0, "exit", elapsed, (), self.containment, resources, captured)
        if reply.get("type") == "error":
            return PoolResult(execution, error=str(reply.get("traceback") or reply.get("error")))
        return PoolResult(execution, value=reply.get("value"))

    def shutdown(self) -> None:
        """Ask the worker to stop, and stop it if it does not."""
        try:
            assert self.process.stdin is not None
            self.process.stdin.write(b'{"type": "stop"}\n')
            self.process.stdin.flush()
            self.process.wait(self.spec.grace_seconds)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._halt()

    def _halt(self) -> None:
        """Stop the worker and whatever it left running, then release its handles."""
        if self.process.poll() is None or (self.job is not None and self.job.active_processes() != 0):
            stop_child(self.process, self.spec.grace_seconds, self.spec.reap_seconds, job=self.job)
        if self.job is not None:
            self.job.close(self.spec.reap_seconds)
            self.job = None
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                self._replies.put(line)
        except (OSError, ValueError):
            pass
        self._replies.put(None)

    def _next(self, deadline: float, cancel: threading.Event | None) -> Any:
        """Return the worker's next message, or why there is none."""
        exited_at: float | None = None
        while True:
            if cancel is not None and cancel.is_set():
                return _CANCELLED
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _EXPIRED
            try:
                line = self._replies.get(timeout=min(_POLL_SECONDS, remaining))
            except queue.Empty:
                if self.process.poll() is not None:
                    # A descendant holding the pipe must not hide the worker's exit.
                    exited_at = exited_at or time.monotonic()
                    if time.monotonic() - exited_at >= _EXIT_SETTLE_SECONDS:
                        return _EXITED
                continue
            if line is None:
                self.process.wait()
                return _EXITED
            try:
                return json.loads(line)
            except ValueError:
                return _EXITED

    def _log_size(self) -> int:
        try:
            return os.path.getsize(self.log)
        except OSError:
            return 0

    def _capture(self, capture: Capture | None, offset: int) -> Mapping[str, object] | None:
        """Copy what this job added to the worker's log."""
        if capture is None:
            return None
        end = self._log_size()
        capture.stdout.parent.mkdir(parents=True, exist_ok=True)
        with self.log.open("rb") as source, capture.stdout.open("wb") as target:
            source.seek(offset)
            remaining = max(0, end - offset)
            # A flood must not be read into memory just to be trimmed afterwards.
            while remaining and (chunk := source.read(min(_COPY_BYTES, remaining))):
                target.write(chunk)
                remaining -= len(chunk)
        return finish_capture(capture)


def _usage_since(before: ResourceUsage | None, after: ResourceUsage | None) -> ResourceUsage | None:
    """Return what a job used of its worker's running totals."""
    if before is None or after is None:
        return None
    processes = None
    if before.processes is not None and after.processes is not None:
        processes = after.processes - before.processes
    return ResourceUsage(after.scope, after.user_seconds - before.user_seconds,
                         after.kernel_seconds - before.kernel_seconds, processes)
