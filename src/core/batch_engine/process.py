"""Jobs that run one supervised child process."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from .batch_queue import Outcome
from .capture import Capture
from .executor import run_child
from .plan import Job, JobContext


def process_job(
    job_id: str, command: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout_seconds: float,
    capture: Capture | None = None, grace_seconds: float = 5.0, reap_seconds: float = 30.0,
    estimated_cost: float = 1.0, writes: Iterable[Path] = (), locks: tuple[str, ...] = (),
    exclusive: bool = False, metadata: Mapping[str, object] | None = None,
) -> Job:
    """Plan a child under a deadline. Its ``Execution`` is the job's value, and a nonzero exit is ``failed``."""

    def work(context: JobContext) -> Outcome:
        execution = run_child(command, cwd=cwd, env=env, timeout_seconds=timeout_seconds,
                              grace_seconds=grace_seconds, reap_seconds=reap_seconds,
                              cancel=context.cancel, capture=capture)
        if execution.trigger == "deadline":
            return Outcome("timed_out", execution, f"deadline of {timeout_seconds:g} s exceeded")
        if execution.trigger == "cancelled":
            return Outcome("cancelled", execution, "cancelled with the batch")
        if execution.cleanup_failed:
            return Outcome("failed", execution, "process cleanup unconfirmed")
        if execution.returncode != 0:
            return Outcome("failed", execution, f"exited with code {execution.returncode}")
        return Outcome("succeeded", execution)

    capture_writes = () if capture is None else tuple(
        path for path in (capture.stdout, capture.stderr) if path is not None
    )
    declared_writes = tuple(dict.fromkeys((*writes, *capture_writes)))
    return Job(job_id, work, estimated_cost=estimated_cost, writes=declared_writes, locks=locks,
               exclusive=exclusive, metadata=metadata or {})
