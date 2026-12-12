"""Run a set of pytest jobs through the engine and report each as a row in plan order."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..batch_engine.batch_queue import Cancelled, JobResult, Stop, run_plan
from ..batch_engine.budget import Budget
from ..batch_engine.plan import Job, JobContext, build_plan
from .outcomes import NO_TESTS_COLLECTED, SuiteOutcome, suite_status

_OPTIONAL_FACTS = ("attempt_id", "containment", "elapsed_seconds", "resources", "report_path", "cases_path",
                   "output_path", "capture", "worker", "worker_error")


@dataclass(frozen=True)
class SuiteJob:
    """One pytest invocation a dispatch may run. ``split`` marks a suite running as several jobs."""

    id: str
    suite: str
    project: str
    interpreter: str
    arguments: tuple[str, ...]
    invocation: Mapping[str, object]
    timeout_seconds: float | None = None
    estimated_cost: float = 1.0
    exclusive: bool = False
    locks: tuple[str, ...] = ()
    split: bool = False
    driver: str = "pytest"
    jobs_per_worker: int | None = None


@dataclass(frozen=True)
class PlannedSuite:
    """A selected suite: its jobs, or why it will not run."""

    suite: str
    jobs: tuple[SuiteJob, ...] = ()
    deferred_reason: str | None = None
    unavailable: tuple[str, ...] = ()


@dataclass
class SuiteDispatch:
    """Rows stay readable if the caller is interrupted, so evidence can record how far a run got."""

    suites: Sequence[PlannedSuite]
    runner: Callable[..., int]
    repository: object
    run_id: str
    keep_workdir: bool = False
    fail_fast: bool = False
    capture_output: bool = False
    progress: Callable[[str], None] | None = None
    runners: Mapping[str, Callable[..., int]] = field(default_factory=dict)
    changed_lines: Mapping[str, Sequence[int]] | None = None
    rows: list[dict[str, Any]] = field(default_factory=list)
    recorded_lines: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    cases: dict[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    warnings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    warnings_omitted: dict[str, int] = field(default_factory=dict)
    _job_rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    _started: set[str] = field(default_factory=set)
    _started_lock: threading.Lock = field(default_factory=threading.Lock)
    _admission_closed: str | None = None

    def __post_init__(self) -> None:
        for planned in self.suites:
            if planned.deferred_reason is not None:
                self.rows.append({"suite": planned.suite, "status": "deferred", "reason": planned.deferred_reason})
                if self.progress is not None:
                    self.progress(f"deferred {planned.suite}: {planned.deferred_reason}")
            elif self._admission_closed is not None:
                self.rows.append({"suite": planned.suite, "status": "not_run", "reason": self._admission_closed})
            elif planned.unavailable:
                self.rows.append({"suite": planned.suite, "status": "unavailable", "reasons": list(planned.unavailable)})
                self._admission_closed = "fail-fast" if self.fail_fast else None
            else:
                for job in planned.jobs:
                    row: dict[str, Any] = {"suite": job.suite, **({"job": job.id} if job.split else {})}
                    self._job_rows[job.id] = row
                    self.rows.append(row)

    @property
    def jobs(self) -> tuple[SuiteJob, ...]:
        return tuple(job for planned in self.suites for job in planned.jobs if job.id in self._job_rows)

    def run(self, budget: Budget) -> None:
        """Run admitted jobs. Admission closed before the queue, by an unavailable suite, runs none of them."""
        if self._admission_closed is not None:
            for row in self._job_rows.values():
                row.update(status="not_run", reason=self._admission_closed)
            return
        plan = build_plan(Job(job.id, self._work(job), estimated_cost=job.estimated_cost, locks=job.locks,
                              exclusive=job.exclusive) for job in self.jobs)
        batch = run_plan(plan, workers=budget.workers, on_result=self._on_result)
        for result in batch.results:
            row = self._job_rows[result.id]
            if result.state == "not_started":
                row.update(status="not_run", reason=batch.stop_reason or "not started")
            elif result.state == "failed":
                row.update(status="error", detail=result.error)
            elif result.state == "cancelled":
                row.setdefault("status", "interrupted")
        self._verify_split_suites()

    def mark_interrupted(self) -> None:
        """Give jobs still without a status their place in an interrupted run."""
        for job_id, row in self._job_rows.items():
            if "status" not in row:
                if job_id in self._started:
                    row["status"] = "interrupted"
                else:
                    row.update(status="not_run", reason="interrupted")

    def _on_result(self, result: JobResult) -> Stop | None:
        if self.progress is not None:
            row = self._job_rows[result.id]
            self.progress(f"{row.get('status', result.state)} {result.id}")
        return result.value if isinstance(result.value, Stop) else None

    def _work(self, job: SuiteJob) -> Callable[[JobContext], Stop | None]:
        def work(context: JobContext) -> Stop | None:
            row = self._job_rows[job.id]
            with self._started_lock:
                self._started.add(job.id)
            counts: dict[str, int] = {}
            execution: dict[str, object] = {}
            try:
                runner = self.runners.get(job.driver, self.runner)
                options: dict[str, Any] = {} if runner is self.runner else {"jobs_per_worker": job.jobs_per_worker}
                if self.changed_lines is not None:
                    options["changed_lines"] = self.changed_lines
                code = runner(self.repository, project=job.project, arguments=list(job.arguments),
                              interpreter=job.interpreter, run_id=self.run_id, keep_workdir=self.keep_workdir,
                              timeout_seconds=job.timeout_seconds, result_observer=counts.update,
                              execution_observer=execution.update, capture_output=self.capture_output,
                              cancel=context.cancel, **options)
            except Cancelled:
                row.update(status="interrupted", reason="cancelled with the batch", invocation=job.invocation)
                raise
            except (OSError, ValueError) as error:
                row.update(status="error", detail=str(error), invocation=job.invocation)
                return _stop(job.suite, execution.get("fault"), fail_fast=self.fail_fast)
            if isinstance(execution.get("changed_lines"), dict):
                self.recorded_lines[job.id] = execution["changed_lines"]  # type: ignore[assignment]
            case_rows = execution.get("cases")
            if isinstance(case_rows, list):
                self.cases[job.id] = case_rows
                raw_warnings = execution.get("warnings")
                self.warnings[job.id] = [{**warning, "owner": job.suite} for warning in
                                         (raw_warnings if isinstance(raw_warnings, list) else [])]
                omitted = execution.get("warnings_omitted")
                self.warnings_omitted[job.id] = omitted if isinstance(omitted, int) else 0
            trigger = str(execution.get("trigger", "exit"))
            fault = execution.get("fault")
            outcome = suite_status(code, counts, trigger=trigger, fault=str(fault) if fault else None,
                                   runner=job.driver)
            if execution.get("worker_error"):
                lines = str(execution["worker_error"]).strip().splitlines()
                outcome = SuiteOutcome("error", detail=(lines[-1] if lines else "worker error")[:500])
            # One file of a split suite may select nothing; run() checks the suite as a whole.
            empty_file = job.split and outcome.reason == NO_TESTS_COLLECTED
            status = "passed" if empty_file else outcome.status
            row.update(status=status, **outcome.fields(), returncode=execution.get("returncode", code),
                       counts=counts, failures=execution.get("failures", []),
                       failures_omitted=execution.get("failures_omitted", 0), invocation=job.invocation)
            row.update({key: execution[key] for key in _OPTIONAL_FACTS if execution.get(key) is not None})
            if trigger in ("deadline", "crashed"):
                row.update({key: execution.get(key) for key in ("in_progress", "timeout_seconds", "termination")})
            elif execution.get("termination"):
                # Processes outlived a normal exit; only unconfirmed cleanup arrives as a fault.
                row["termination"] = execution["termination"]
            return _stop(job.suite, fault, fail_fast=self.fail_fast and status != "passed")

        return work

    def _verify_split_suites(self) -> None:
        """A split suite whose files all selected nothing is unverified, as one job would have been."""
        for planned in self.suites:
            rows = [self._job_rows[job.id] for job in planned.jobs if job.split and job.id in self._job_rows]
            if rows and all(row.get("reason") == NO_TESTS_COLLECTED for row in rows):
                for row in rows:
                    row["status"] = "unverified"


def _stop(suite: str, fault: object, *, fail_fast: bool) -> Stop | None:
    """A runner fault stops admission and cancels running jobs; fail-fast lets them finish."""
    if fault:
        return Stop(f"runner fault in {suite}: {fault}", cancel_running=True)
    return Stop("fail-fast") if fail_fast else None
