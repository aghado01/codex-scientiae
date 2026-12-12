"""Run one attempt in a host's workspace: pytest in a fresh process, or ``unittest`` on a pooled worker."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from ..batch_engine.executor import valid_limit
from ..batch_engine.pool import WorkerPool, WorkerSpec
from .evidence import CASES_FILENAME, OUTPUT_FILENAME
from .host import Host
from .lines import write_request
from .outcomes import RecordError
from .suite import EvidenceSink, SuiteAttempt, SuiteLimits, run_pooled_unittest, run_pytest_suite, validate_arguments
from .unittest_worker import ENTRY as UNITTEST_ENTRY

DEFAULT_TIMEOUT_SECONDS = 1800.0


class LaunchError(ValueError):
    """An attempt could not start: bad arguments, a missing interpreter, or a folder outside the repository."""


def run_pytest(
    host: Host,
    *,
    project: str,
    arguments: Sequence[str],
    interpreter: str | None = None,
    working_directory: str | Path = ".",
    run_id: str | None = None,
    keep_workdir: bool = False,
    timeout_seconds: float | None = None,
    result_observer: Callable[[dict[str, int]], None] | None = None,
    execution_observer: Callable[[dict[str, object]], None] | None = None,
    capture_output: bool = False,
    cancel: threading.Event | None = None,
    changed_lines: Mapping[str, Sequence[int]] | None = None,
) -> int:
    """Run pytest in the selected interpreter under a deadline and clean its workspace unless retained.

    Returns pytest's exit code, or 2 after a deadline or a runner fault: unconfirmed process
    cleanup or a failed evidence write. A failed evidence write keeps the workspace, which then
    holds the only copy of the case records. ``result_observer`` receives case counts;
    ``execution_observer`` receives the trigger, termination actions, any fault, bounded
    failing cases, and the cases in progress. ``capture_output`` sends child output to a file
    kept with evidence for suites that did not pass. Setting ``cancel`` stops the child.
    ``changed_lines``, repository-relative paths and line numbers, records which of them ran.
    """
    try:
        validate_arguments(arguments)
    except ValueError as error:
        raise LaunchError(str(error)) from error

    def launch(attempt: SuiteAttempt, limits: SuiteLimits, evidence: EvidenceSink,
               record_outcome: Callable[[int | None], None]) -> int:
        return run_pytest_suite(attempt, limits=limits, evidence=evidence, record_outcome=record_outcome,
                                result_observer=result_observer, execution_observer=execution_observer, cancel=cancel)

    return _run_attempt(host, "pytest", launch, project=project, arguments=arguments, interpreter=interpreter,
                        working_directory=working_directory, run_id=run_id, keep_workdir=keep_workdir,
                        timeout_seconds=timeout_seconds, capture_output=capture_output, changed_lines=changed_lines)


def run_unittest(
    host: Host,
    *,
    pool: WorkerPool,
    worker_environment: Mapping[str, str],
    worker_logs: Path,
    project: str,
    arguments: Sequence[str],
    interpreter: str | None = None,
    run_id: str | None = None,
    keep_workdir: bool = False,
    timeout_seconds: float | None = None,
    result_observer: Callable[[dict[str, int]], None] | None = None,
    execution_observer: Callable[[dict[str, object]], None] | None = None,
    capture_output: bool = False,
    cancel: threading.Event | None = None,
    keyword: str | None = None,
    jobs_per_worker: int | None = None,
    changed_lines: Mapping[str, Sequence[int]] | None = None,
) -> int:
    """Run test files with ``unittest`` on a pooled worker in the selected interpreter."""
    executable = _interpreter(interpreter)
    root = host.repository
    # The worker imports the harness by path, so it runs under any interpreter without installing it.
    spec = WorkerSpec(str(executable), UNITTEST_ENTRY, root, worker_environment, worker_logs,
                      python_path=(str(Path(__file__).resolve().parents[2]),), jobs_per_worker=jobs_per_worker)

    def launch(attempt: SuiteAttempt, limits: SuiteLimits, evidence: EvidenceSink,
               record_outcome: Callable[[int | None], None]) -> int:
        return run_pooled_unittest(attempt, pool=pool, spec=spec, limits=limits, evidence=evidence,
                                   record_outcome=record_outcome, result_observer=result_observer,
                                   execution_observer=execution_observer, cancel=cancel, keyword=keyword)

    return _run_attempt(host, "unittest", launch, project=project, arguments=arguments, interpreter=interpreter,
                        working_directory=".", run_id=run_id, keep_workdir=keep_workdir,
                        timeout_seconds=timeout_seconds, capture_output=capture_output, changed_lines=changed_lines)


def _run_attempt(
    host: Host,
    task: str,
    launch: Callable[[SuiteAttempt, SuiteLimits, EvidenceSink, Callable[[int | None], None]], int],
    *,
    project: str,
    arguments: Sequence[str],
    interpreter: str | None,
    working_directory: str | Path,
    run_id: str | None,
    keep_workdir: bool,
    timeout_seconds: float | None,
    capture_output: bool,
    changed_lines: Mapping[str, Sequence[int]] | None = None,
) -> int:
    """Allocate an attempt's workspace, run it, and clean up unless the workspace must stay."""
    root = host.repository
    cwd = (root / working_directory).resolve()
    if not cwd.is_relative_to(root) or not cwd.is_dir():
        raise LaunchError("test working directory must exist inside the repository")
    executable = _interpreter(interpreter)
    timeout = DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    if not valid_limit(timeout):
        raise LaunchError("test timeout must be a positive finite number of seconds")
    workspace = host.workspace(project, task, run_id=run_id)
    if keep_workdir:
        print(f"Retaining test workspace: {workspace.path}", file=sys.stderr)
    evidence = EvidenceSink(lambda payload, cases, output: host.publish(
        workspace.run_id, workspace.attempt_id, payload, cases, output))

    def record_outcome(returncode: int | None) -> None:
        if returncode is None:
            workspace.record_interrupted()
        else:
            workspace.record_result(returncode)

    try:
        lines = None
        if changed_lines is not None:
            lines = workspace.reports_dir / "lines-request.json"
            write_request(lines, root, changed_lines, workspace.reports_dir / "lines.json")
        attempt = SuiteAttempt(
            project=project, run_id=workspace.run_id, attempt_id=workspace.attempt_id, root=root,
            interpreter=executable, arguments=arguments, cwd=cwd,
            environment=workspace.child_environment(coverage=True),
            records=workspace.reports_dir / CASES_FILENAME,
            basetemp=workspace.path / task,
            cache_dir=workspace.path / "cache",
            output=workspace.reports_dir / OUTPUT_FILENAME if capture_output else None,
            lines=lines,
        )
        return launch(attempt, SuiteLimits(timeout), evidence, record_outcome)
    except RecordError as error:
        raise LaunchError(str(error)) from error
    finally:
        if not keep_workdir:
            if evidence.errors:
                print(f"Retaining test workspace after a failed evidence write: {workspace.path}",
                      file=sys.stderr, flush=True)
            else:
                workspace.cleanup()


def _interpreter(interpreter: str | None) -> Path:
    # Resolving a POSIX venv's python symlink would select the base environment.
    executable = Path(sys.executable if interpreter is None else interpreter).expanduser().absolute()
    if not executable.is_file():
        raise LaunchError("test interpreter is unavailable")
    return executable
