"""A greedy queue: an idle worker takes the next job it may run, up to the budget.

Results return in plan order whatever order jobs finish in. A job's failure is data and does not
stop its siblings. ``on_result`` may stop admission, and running jobs finish unless it also
cancels them. Interrupting the caller cancels running jobs, drains them, and re-raises.
"""

from __future__ import annotations

import math
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from .plan import Job, JobContext, Plan

_WAIT_SECONDS = 0.1
_NOT_STARTED = "not_started"


class Cancelled(BaseException):
    """Raised inside a job when the batch cancels it."""


@dataclass(frozen=True)
class Outcome:
    """A job's own verdict: ``succeeded``, ``failed``, ``timed_out``, or ``cancelled``."""

    state: str
    value: object = None
    error: str | None = None


@dataclass(frozen=True)
class Stop:
    """Stop admitting jobs, and optionally cancel the running ones."""

    reason: str
    cancel_running: bool = False


@dataclass(frozen=True)
class JobResult:
    """One job's terminal state; ``dispatch_index`` is its queue position, or ``None`` if it never started."""

    id: str
    index: int
    state: str
    value: object = None
    error: str | None = None
    dispatch_index: int | None = None
    elapsed_seconds: float | None = None


@dataclass(frozen=True)
class BatchResult:
    """Results in plan order, why admission stopped, and whether every worker was seen to finish."""

    results: tuple[JobResult, ...]
    workers: int
    elapsed_seconds: float
    stop_reason: str | None
    cleanup: str

    @property
    def summary(self) -> dict[str, int]:
        return dict(Counter(result.state for result in self.results))


def run_plan(
    plan: Plan, *, workers: int, on_result: Callable[[JobResult], Stop | None] | None = None,
    on_start: Callable[[Job, int], None] | None = None,
    cancel: threading.Event | None = None, cleanup_seconds: float = 120.0,
    deadline_seconds: float | None = None,
) -> BatchResult:
    """Run a plan's jobs on up to ``workers`` threads and return once they have all ended."""
    if plan.jobs and workers < 1:
        raise ValueError("a plan with jobs needs at least one worker")
    if deadline_seconds is not None and (
        isinstance(deadline_seconds, bool) or not math.isfinite(deadline_seconds) or deadline_seconds <= 0
    ):
        raise ValueError("deadline_seconds must be positive and finite")
    return _Batch(
        plan, max(1, workers), on_result, on_start, cancel or threading.Event(),
        cleanup_seconds, deadline_seconds,
    ).run()


class _Batch:
    def __init__(
        self, plan: Plan, workers: int, on_result: Callable[[JobResult], Stop | None] | None,
        on_start: Callable[[Job, int], None] | None, cancel: threading.Event,
        cleanup_seconds: float, deadline_seconds: float | None,
    ) -> None:
        self.plan = plan
        self.workers = workers
        self.on_result = on_result
        self.on_start = on_start
        self.cancel = cancel
        self.cleanup_seconds = cleanup_seconds
        self.deadline_seconds = deadline_seconds
        self.deadline: float | None = None
        self.condition = threading.Condition()
        self.pending = list(plan.dispatch_order)
        self.results: dict[int, JobResult] = {}
        self.active: set[int] = set()
        self.held_locks: set[str] = set()
        self.dispatched = 0
        self.stop_reason: str | None = None
        self.fatal: BaseException | None = None

    def run(self) -> BatchResult:
        started = time.monotonic()
        self.deadline = None if self.deadline_seconds is None else started + self.deadline_seconds
        threads = [threading.Thread(target=self._worker, name=f"batch-worker-{number}", daemon=True)
                   for number in range(min(self.workers, len(self.pending)))]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                while thread.is_alive():
                    if self.deadline is not None and time.monotonic() >= self.deadline:
                        self._halt("batch_deadline")
                    thread.join(_WAIT_SECONDS)
        except BaseException as error:
            self._halt("interrupted")
            self.fatal = self.fatal or error
        cleanup = self._drain(threads)
        if self.fatal is not None:
            raise self.fatal
        for index, job in enumerate(self.plan.jobs):
            self.results.setdefault(index, JobResult(job.id, index, _NOT_STARTED, error=self.stop_reason))
        return BatchResult(tuple(self.results[index] for index in range(len(self.plan.jobs))), self.workers,
                           time.monotonic() - started, self.stop_reason, cleanup)

    def _drain(self, threads: list[threading.Thread]) -> str:
        limit = time.monotonic() + self.cleanup_seconds
        for thread in threads:
            if thread.ident is not None:
                thread.join(max(0.0, limit - time.monotonic()))
        return "incomplete" if any(thread.is_alive() for thread in threads) else "confirmed"

    def _halt(self, reason: str) -> None:
        with self.condition:
            self.stop_reason = self.stop_reason or reason
            self.condition.notify_all()
        self.cancel.set()

    def _worker(self) -> None:
        while True:
            with self.condition:
                index = self._wait_for_job()
                if index is None:
                    return
                dispatch_index = self.dispatched
                self.dispatched += 1
                if self.on_start is not None and self.fatal is None:
                    try:
                        self.on_start(self.plan.jobs[index], dispatch_index)
                    except BaseException as fatal:
                        self.active.discard(index)
                        self.held_locks.difference_update(self.plan.jobs[index].locks)
                        self.fatal = fatal
                        self.stop_reason = self.stop_reason or "interrupted"
                        self.cancel.set()
                        self.condition.notify_all()
                        return
            result = self._execute(index, dispatch_index)
            with self.condition:
                self._finish(index, result)
                self.condition.notify_all()

    def _wait_for_job(self) -> int | None:
        """Return the next job to run, waiting while the running ones hold what it needs."""
        while self.pending and self.stop_reason is None and not self.cancel.is_set():
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.stop_reason = self.stop_reason or "batch_deadline"
                self.cancel.set()
                return None
            for index in self.pending:
                job = self.plan.jobs[index]
                if job.exclusive and self.active:
                    break
                if self._exclusive_running() or self.held_locks.intersection(job.locks):
                    continue
                self.pending.remove(index)
                self.active.add(index)
                self.held_locks.update(job.locks)
                return index
            self.condition.wait(_WAIT_SECONDS)
        return None

    def _exclusive_running(self) -> bool:
        return any(self.plan.jobs[index].exclusive for index in self.active)

    def _execute(self, index: int, dispatch_index: int) -> JobResult:
        job = self.plan.jobs[index]
        started = time.monotonic()
        state: str = "succeeded"
        value: object = None
        error: str | None = None
        try:
            returned = job.work(JobContext(job, self.cancel))
            if isinstance(returned, Outcome):
                state, value, error = returned.state, returned.value, returned.error
            else:
                value = returned
        except Cancelled as cancelled:
            state, error = "cancelled", str(cancelled) or None
        except Exception as failure:  # A job's failure is data for its siblings.
            state, error = "failed", f"{type(failure).__name__}: {failure}"
        except BaseException as fatal:  # Interruptions stop the batch and reach the caller.
            state, error = "cancelled", type(fatal).__name__
            self._halt("interrupted")
            with self.condition:
                self.fatal = self.fatal or fatal
        return JobResult(job.id, index, state, value, error, dispatch_index, time.monotonic() - started)

    def _finish(self, index: int, result: JobResult) -> None:
        self.results[index] = result
        self.active.discard(index)
        self.held_locks.difference_update(self.plan.jobs[index].locks)
        if self.on_result is None or self.fatal is not None:
            return
        try:
            stop = self.on_result(result)
        except BaseException as fatal:
            self.fatal = fatal
            self.stop_reason = self.stop_reason or "interrupted"
            self.cancel.set()
            return
        if stop is not None:
            self.stop_reason = self.stop_reason or stop.reason
            if stop.cancel_running:
                self.cancel.set()
