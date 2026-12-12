"""One pytest suite attempt: launch under a deadline, read case records, and publish evidence."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ..batch_engine.batch_queue import Cancelled
from ..batch_engine.capture import Capture
from ..batch_engine.executor import CLEANUP_FAILURES, Execution, run_child
from ..batch_engine.pool import WorkerPool, WorkerSpec
from ..batch_engine.rollups import RollupError
from .case_rollups import suite_rollups
from .evidence import CASES_FILENAME, OUTPUT_FILENAME, repository_relative
from .lines import LINES_OPTION, read_recorded
from .outcomes import RECORDS_OPTION, RecordError, SuiteOutcome, read_case_records, suite_status

PLUGIN = f"{__package__}.plugin"
CLEANUP_FAULT = "process cleanup unconfirmed"


@dataclass(frozen=True)
class SuiteAttempt:
    """Identities, scratch paths, and the prepared environment a repository assigns to one attempt.

    Evidence paths are written relative to ``root``. ``records``, ``basetemp``, ``cache_dir``,
    ``output``, and ``lines`` are scratch paths the caller owns and cleans. Without ``output`` the
    child inherits the console. ``lines`` is a request, from ``lines.write_request``, for which
    changed lines run.
    """

    project: str
    run_id: str
    attempt_id: str
    root: Path
    interpreter: Path
    arguments: Sequence[str]
    cwd: Path
    environment: Mapping[str, str]
    records: Path
    basetemp: Path
    cache_dir: Path
    output: Path | None = None
    lines: Path | None = None


@dataclass(frozen=True)
class SuiteLimits:
    """The suite deadline, stop budgets, and the bounds on failing cases a result carries."""

    timeout_seconds: float
    grace_seconds: float = 5.0
    reap_seconds: float = 30.0
    failure_limit: int = 20
    message_limit: int = 240


class EvidenceSink:
    """Publishes through a repository's writer and collects write failures as runner faults."""

    def __init__(self, writer: Callable[[Mapping[str, object], Path | None, Path | None], Path]) -> None:
        self._writer = writer
        self.errors: list[str] = []

    def publish(
        self, payload: Mapping[str, object], cases_source: Path | None, output_source: Path | None = None,
    ) -> Path | None:
        try:
            return self._writer(payload, cases_source, output_source)
        except (OSError, ValueError) as error:
            self.errors.append(f"evidence write failed: {error}")
            print(f"test launcher: could not retain test evidence: {error}", file=sys.stderr, flush=True)
            return None


def run_pytest_suite(
    attempt: SuiteAttempt,
    *,
    limits: SuiteLimits,
    evidence: EvidenceSink,
    record_outcome: Callable[[int | None], None],
    result_observer: Callable[[dict[str, int]], None] | None = None,
    execution_observer: Callable[[dict[str, object]], None] | None = None,
    cancel: threading.Event | None = None,
) -> int:
    """Run pytest in the attempt's interpreter under its deadline and publish the result.

    Returns pytest's exit code, or 2 after a deadline or a runner fault: unconfirmed process
    cleanup or a failed evidence write. Setting ``cancel`` stops the child, publishes it as
    interrupted, and raises ``Cancelled``. ``record_outcome`` receives the exit code, or ``None``
    when the child was interrupted or not reaped. ``result_observer`` receives case counts;
    ``execution_observer`` receives the trigger, termination actions, any fault, bounded
    failing cases, the cases in progress, and every case row under ``cases``, or ``None`` when
    the child wrote no records. Malformed case records raise ``RecordError`` after their
    evidence is published. A rollup that does not reconcile is a runner fault.
    """
    environment = dict(attempt.environment)
    environment.pop("PYTEST_ADDOPTS", None)
    environment["PYTEST_CACHE_DIR"] = str(attempt.cache_dir)
    if attempt.output is not None:
        environment.setdefault("PYTHONIOENCODING", "utf-8")
    command = [
        str(attempt.interpreter), "-m", "pytest", *attempt.arguments,
        "--basetemp", str(attempt.basetemp),
        "-o", f"cache_dir={attempt.cache_dir}",
        "-p", PLUGIN, f"{RECORDS_OPTION}={attempt.records}",
        *([f"{LINES_OPTION}={attempt.lines}"] if attempt.lines is not None else []),
    ]
    stop_actions: list[str] = []
    capture = Capture(attempt.output) if attempt.output is not None else None
    try:
        execution = run_child(command, cwd=attempt.cwd, env=environment, timeout_seconds=limits.timeout_seconds,
                              grace_seconds=limits.grace_seconds, reap_seconds=limits.reap_seconds,
                              on_interrupted=stop_actions.extend, cancel=cancel, capture=capture)
    except BaseException:
        _publish_interrupted(attempt, limits, evidence, record_outcome, stop_actions)
        raise
    return _finish_attempt(attempt, execution, limits=limits, evidence=evidence, record_outcome=record_outcome,
                           result_observer=result_observer, execution_observer=execution_observer)


def run_pooled_unittest(
    attempt: SuiteAttempt,
    *,
    pool: WorkerPool,
    spec: WorkerSpec,
    limits: SuiteLimits,
    evidence: EvidenceSink,
    record_outcome: Callable[[int | None], None],
    result_observer: Callable[[dict[str, int]], None] | None = None,
    execution_observer: Callable[[dict[str, object]], None] | None = None,
    cancel: threading.Event | None = None,
    keyword: str | None = None,
) -> int:
    """Run test files with ``unittest`` on a pooled worker and publish the result as ``run_pytest_suite`` does.

    ``attempt.arguments`` are test files, directories, or test IDs. A worker that crashes, or a job
    that cannot run, reports ``error`` with the reason under ``worker_error``, and later jobs still run.
    """
    attempt.basetemp.mkdir(parents=True, exist_ok=True)
    payload = {"root": str(attempt.root), "targets": list(attempt.arguments), "records": str(attempt.records),
               "temp": str(attempt.basetemp), "keyword": keyword,
               **({"lines": str(attempt.lines)} if attempt.lines is not None else {})}
    capture = Capture(attempt.output) if attempt.output is not None else None
    try:
        result = pool.run(spec, payload, timeout_seconds=limits.timeout_seconds, cancel=cancel, capture=capture)
    except BaseException:
        _publish_interrupted(attempt, limits, evidence, record_outcome, ())
        raise
    execution = result.execution
    if execution.trigger == "exit":
        value = result.value if isinstance(result.value, dict) else {}
        execution = replace(execution, returncode=value.get("returncode", 3))
    return _finish_attempt(attempt, execution, limits=limits, evidence=evidence, record_outcome=record_outcome,
                           result_observer=result_observer, execution_observer=execution_observer, runner="unittest",
                           worker_error=result.error, worker={"pid": result.worker_pid, "reused": result.reused})


def _evidence_base(attempt: SuiteAttempt, limits: SuiteLimits) -> dict[str, object]:
    return {
        "kind": "test.suite", "project": attempt.project, "run_id": attempt.run_id,
        "attempt_id": attempt.attempt_id,
        "invocation": {
            "interpreter": repository_relative(attempt.interpreter, attempt.root),
            "arguments": list(attempt.arguments), "cwd": repository_relative(attempt.cwd, attempt.root),
            "timeout_seconds": limits.timeout_seconds,
        },
    }


def _publish_interrupted(
    attempt: SuiteAttempt, limits: SuiteLimits, evidence: EvidenceSink, record_outcome: Callable[[int | None], None],
    stop_actions: Sequence[str],
) -> None:
    record_outcome(None)
    unconfirmed = not CLEANUP_FAILURES.isdisjoint(stop_actions)
    if unconfirmed:
        print(f"Test runner fault: {CLEANUP_FAULT}", file=sys.stderr, flush=True)
    evidence.publish({**_evidence_base(attempt, limits), "status": "interrupted", "termination": list(stop_actions),
                      **({"detail": CLEANUP_FAULT} if unconfirmed else {})}, attempt.records, attempt.output)


def _finish_attempt(
    attempt: SuiteAttempt,
    execution: Execution,
    *,
    limits: SuiteLimits,
    evidence: EvidenceSink,
    record_outcome: Callable[[int | None], None],
    result_observer: Callable[[dict[str, int]], None] | None,
    execution_observer: Callable[[dict[str, object]], None] | None,
    runner: str = "pytest",
    worker_error: str | None = None,
    worker: Mapping[str, object] | None = None,
) -> int:
    """Read an ended attempt's records, roll them up, publish its evidence, and return its exit code."""
    root = attempt.root
    records = attempt.records
    timeout = limits.timeout_seconds
    base = _evidence_base(attempt, limits)

    def publish(payload: dict[str, object], *, keep_cases: bool = True) -> Path | None:
        return evidence.publish({**base, **payload}, records if keep_cases else None,
                                attempt.output if keep_cases else None)

    if execution.trigger == "cancelled":
        record_outcome(None)
        publish({"status": "interrupted", "termination": list(execution.actions),
                 "elapsed_seconds": round(execution.elapsed_seconds, 3)})
        raise Cancelled("cancelled with the batch")
    record_outcome(execution.returncode)
    facts: dict[str, object] = {
        "trigger": execution.trigger, "returncode": execution.returncode,
        "containment": execution.containment, "timeout_seconds": timeout,
        "elapsed_seconds": round(execution.elapsed_seconds, 3),
        "resources": (execution.resources.fields(execution.elapsed_seconds)
                      if execution.resources is not None else None),
        "termination": list(execution.actions),
        **({"capture": dict(execution.capture)} if execution.capture is not None else {}),
        **({"worker": dict(worker)} if worker is not None else {}),
        **({"worker_error": worker_error} if worker_error else {}),
    }
    if attempt.lines is not None:
        facts["changed_lines"] = read_recorded(attempt.lines) or {
            "unavailable": "the test process ended without recording its lines"}
    try:
        summary = read_case_records(records, failure_limit=limits.failure_limit,
                                    message_limit=limits.message_limit) if records.is_file() else None
    except RecordError as error:
        # Preserve the raw records that failed to parse before the caller cleans them.
        publish({"status": "error", "detail": f"invalid case records: {error}", **facts})
        if execution_observer is not None:
            execution_observer({**facts, "fault": _fault(execution, evidence.errors)})
        raise RecordError(f"{runner} wrote invalid case records: {error}") from error
    counts = dict(summary.counts) if summary is not None else {}
    if result_observer is not None and summary is not None:
        result_observer(dict(counts))
    in_progress = list(summary.in_progress) if summary is not None else []
    failures = list(summary.failures) if summary is not None else []
    failures_omitted = summary.failures_omitted if summary is not None else 0
    rollups: dict[str, object] = {}
    if summary is not None:
        try:
            rollups["rollups"] = suite_rollups(summary.rows, counts, in_progress=len(in_progress),
                                               elapsed_seconds=round(execution.elapsed_seconds, 3),
                                               warnings=summary.warnings, warnings_omitted=summary.warnings_omitted)
        except RollupError as error:
            evidence.errors.append(f"rollup failed: {error}")
    outcome = suite_status(execution.returncode, counts or None, trigger=execution.trigger,
                           fault=_fault(execution, evidence.errors), runner=runner)
    if worker_error:
        outcome = SuiteOutcome("error", detail=_first_line(worker_error))
    # A passing suite keeps only its compact result; case records stay for every other outcome.
    keep_cases = outcome.status != "passed" and records.is_file()
    report_path = publish({
        "status": outcome.status, **outcome.fields(), **facts, "in_progress": in_progress,
        "counts": counts, "failures": failures, "failures_omitted": failures_omitted,
        "cases_retained": keep_cases, **rollups,
    }, keep_cases=keep_cases)
    cases_path = (repository_relative(report_path.with_name(CASES_FILENAME), root)
                  if report_path is not None and keep_cases else None)
    output_path = (repository_relative(report_path.with_name(OUTPUT_FILENAME), root)
                   if report_path is not None and keep_cases and attempt.output is not None else None)
    fault = _fault(execution, evidence.errors)
    if execution_observer is not None:
        execution_observer({
            "run_id": attempt.run_id, "attempt_id": attempt.attempt_id, **facts, "fault": fault,
            "in_progress": in_progress, "failures": failures, "failures_omitted": failures_omitted,
            "report_path": repository_relative(report_path, root) if report_path is not None else None,
            "cases_path": cases_path, "output_path": output_path,
            "cases": list(summary.rows) if summary is not None else None,
            "warnings": list(summary.warnings) if summary is not None else [],
            "warnings_omitted": summary.warnings_omitted if summary is not None else 0,
        })
    if execution.trigger == "exit" and execution.actions:
        print(f"Test child left processes running after exit: {', '.join(execution.actions)}",
              file=sys.stderr, flush=True)
    if fault is not None:
        print(f"Test runner fault: {fault}", file=sys.stderr, flush=True)
    if execution.trigger == "deadline":
        running = ", ".join(in_progress) or "none recorded"
        print(f"Test deadline of {timeout:g} s exceeded; case in progress: {running}",
              file=sys.stderr, flush=True)
        return 2
    if fault is not None or execution.trigger == "crashed" or worker_error:
        return 2
    assert execution.returncode is not None
    return execution.returncode


def _first_line(text: str) -> str:
    """Name an error by the last line of its traceback, which is the exception, or else its only line."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1][:500] if lines else text[:500]


def validate_arguments(arguments: Sequence[str]) -> None:
    """Reject overrides of launcher-owned pytest paths, plugin options, and hidden arguments."""
    for index, argument in enumerate(arguments):
        if argument == "--" or argument == "--basetemp" or argument.startswith("--basetemp="):
            raise ValueError("the test launcher owns --basetemp and the argument separator")
        following = arguments[index + 1] if index + 1 < len(arguments) else ""
        plugin = following if argument == "-p" else argument[2:] if argument.startswith("-p") else ""
        if (argument.startswith((RECORDS_OPTION, LINES_OPTION))
                or plugin.strip().removeprefix("no:") in (PLUGIN, "test-harness-records")):
            raise ValueError("the test launcher owns its case-record plugin and options")
        override = None
        if argument in {"-o", "--override-ini"} and index + 1 < len(arguments):
            override = arguments[index + 1]
        elif argument.startswith("--override-ini="):
            override = argument.split("=", 1)[1]
        elif argument.startswith("-o"):
            override = argument[2:].lstrip("=")
        if override:
            name, _, value = override.partition("=")
            if name.strip() == "cache_dir" or (name.strip() == "addopts" and value.strip()):
                raise ValueError("the test launcher owns cache_dir; pass pytest options explicitly")


def _fault(execution: Execution, evidence_errors: Sequence[str]) -> str | None:
    """Name the controller failures that outrank the suite's own result."""
    parts = [CLEANUP_FAULT] if execution.cleanup_failed else []
    return "; ".join([*parts, *evidence_errors]) or None
