"""Case-record summaries, suite status normalization, and aggregate precedence."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RECORD_VERSION = 1
RECORDS_OPTION = "--test-harness-records"
_COMMON_FIELDS = frozenset({"version", "kind", "case"})
_RESULT_FIELDS = _COMMON_FIELDS | {"outcome", "phase", "message", "subtests", "durations", "exception", "location", "frames",
                                   "traceback", "captured", "detail_omitted", "detail_error"}
_RECORD_FIELDS = {
    "case_started": _COMMON_FIELDS, "case_finished": _RESULT_FIELDS, "collection": _RESULT_FIELDS,
    "warning": _COMMON_FIELDS | {"category", "when", "location", "message"},
    "warnings_omitted": _COMMON_FIELDS | {"count"},
}
CASE_OUTCOMES = ("passed", "skipped", "failed", "error")
RUNNER_FAULTS = frozenset({"error", "timed_out"})
DETAIL_LIMIT = 16 * 1024
_OUTSIDE_PROJECT = frozenset({".venv", ".venvs", "site-packages", "dist-packages", "node_modules"})
_TRUNCATED = "[earlier output truncated]\n"
NO_TESTS_COLLECTED = "no tests collected"
RECORD_FILE_LIMIT = 64 * 1024 * 1024
_COUNT_KEYS = {"failed": "failures", "error": "errors", "skipped": "skipped"}


class RecordError(ValueError):
    """A case-record file is malformed before its final line."""


@dataclass(frozen=True)
class CaseSummary:
    """Case counts, bounded failing cases, the cases started but not finished, a row per case, and warnings."""

    counts: dict[str, int]
    failures: tuple[dict[str, str], ...]
    failures_omitted: int
    in_progress: tuple[str, ...]
    rows: tuple[dict[str, Any], ...] = ()
    warnings: tuple[dict[str, Any], ...] = ()
    warnings_omitted: int = 0


@dataclass(frozen=True)
class SuiteOutcome:
    """A suite status with an optional failure detail or incomplete-verification reason."""

    status: str
    detail: str | None = None
    reason: str | None = None

    def fields(self) -> dict[str, str]:
        return {name: value for name, value in (("detail", self.detail), ("reason", self.reason))
                if value is not None}


def project_path(raw: str, root: Path) -> str | None:
    """Return a repository-relative POSIX path, or ``None`` for a file outside the project."""
    try:
        relative = (Path.cwd() / raw).resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    return None if _OUTSIDE_PROJECT.intersection(relative.parts) else relative.as_posix()


def bounded_tail(text: str) -> str:
    """Keep the end of a long traceback or captured stream, which is where the failure is."""
    return text if len(text) <= DETAIL_LIMIT else f"{_TRUNCATED}{text[-DETAIL_LIMIT:]}"


def read_case_records(path: Path, *, failure_limit: int, message_limit: int) -> CaseSummary:
    """Summarize a record file after the writer has exited; a torn final line is ignored."""
    # The writer bounds itself, but a child can write anything there, so the reader checks too.
    if path.is_symlink() or path.stat().st_size > RECORD_FILE_LIMIT:
        raise RecordError(f"case records must be a regular file of at most {RECORD_FILE_LIMIT} bytes")
    lines = path.read_bytes().split(b"\n")
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    started: dict[str, None] = {}
    failures: list[dict[str, str]] = []
    rows: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    warnings_omitted = 0
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        record = _parse(line)
        if record is None:
            if number == len(lines):
                break
            raise RecordError(f"malformed case record on line {number}")
        case, kind = record["case"], record["kind"]
        unknown = sorted(set(record) - _RECORD_FIELDS.get(kind, frozenset()))
        if kind in _RECORD_FIELDS and unknown:
            raise RecordError(f"unknown fields on line {number}: {', '.join(unknown)}")
        if kind == "case_started":
            started[case] = None
            continue
        if kind == "warning":
            warnings.append({"id": case or "(session)", "outcome": "warning", "category": str(record.get("category")),
                             "message": str(record.get("message") or "")[:message_limit],
                             "location": record.get("location")})
            continue
        if kind == "warnings_omitted":
            warnings_omitted += int(record.get("count") or 0)
            continue
        if kind not in ("case_finished", "collection") or record.get("outcome") not in CASE_OUTCOMES:
            raise RecordError(f"unsupported case record on line {number}")
        started.pop(case, None)
        outcome = record["outcome"]
        counts["tests"] += 1
        if outcome in _COUNT_KEYS:
            counts[_COUNT_KEYS[outcome]] += 1
        phase, message = str(record.get("phase") or ""), str(record.get("message") or "")[:message_limit]
        durations = record.get("durations")
        rows.append({"id": case, "outcome": outcome, "phase": phase, "message": message,
                     "exception": record.get("exception"), "location": record.get("location"),
                     "durations": durations if isinstance(durations, dict) else None,
                     "duration_seconds": round(sum(durations.values()), 6) if isinstance(durations, dict) else None})
        if outcome in ("failed", "error"):
            failures.append({"case": case, "phase": phase, "message": message})
    return CaseSummary(counts, tuple(failures[:failure_limit]), max(0, len(failures) - failure_limit),
                       tuple(started), tuple(rows), tuple(warnings), warnings_omitted)


def suite_status(
    exit_code: int | None, counts: Mapping[str, int] | None, *, trigger: str = "exit", fault: str | None = None,
    runner: str = "pytest",
) -> SuiteOutcome:
    """Map an exit code, case counts, and the controller trigger to a status.

    The trigger is ``exit``, ``deadline``, or ``crashed`` for a pooled worker that died. ``fault``
    names a controller failure, such as unconfirmed process cleanup. It outranks the runner's
    result and, after a deadline, is recorded as detail so ``timed_out`` stays the cause. Exit codes
    mean what pytest's do, whichever ``runner`` produced them.
    """
    if trigger == "deadline":
        return SuiteOutcome("timed_out", detail=fault)
    if trigger == "crashed":
        return SuiteOutcome("error", detail=fault or f"{runner} worker exited with code {exit_code}")
    if trigger != "exit":
        raise ValueError(f"unknown controller trigger: {trigger}")
    if fault is not None:
        return SuiteOutcome("error", detail=fault)
    if exit_code == 0:
        if not counts or counts["tests"] <= counts["skipped"]:
            return SuiteOutcome("unverified")
        return SuiteOutcome("partial" if counts["skipped"] else "passed")
    if exit_code == 1:
        return SuiteOutcome("failed")
    if exit_code == 2:
        return SuiteOutcome("failed", detail=f"collection error or {runner} interruption")
    if exit_code == 3:
        return SuiteOutcome("error", detail=f"{runner} internal error")
    if exit_code == 4:
        return SuiteOutcome("error", detail=f"{runner} usage error")
    if exit_code == 5:
        return SuiteOutcome("unverified", reason=NO_TESTS_COLLECTED)
    return SuiteOutcome("error", detail=f"{runner} exited with code {exit_code}")


def aggregate_status(statuses: Iterable[str]) -> tuple[int, str]:
    """Return a run's exit code and status: 4 for infrastructure faults, 3 for a deadline or interruption, 1 for test
    failures, 3 for checks that did not finish or verify anything, and 0 for passes and deferrals.

    A failure outranks suites it stopped from starting, so a fail-fast run exits 1. Exit 2 is left for an
    invalid invocation, which never reaches this point.
    """
    seen = set(statuses)
    if not seen:
        return 0, "not_selected"
    if "error" in seen:
        return 4, "error"
    if "timed_out" in seen:
        return 3, "timed_out"
    if "interrupted" in seen:
        return 3, "interrupted"
    if "failed" in seen:
        return 1, "failed"
    if seen - {"passed", "deferred"}:
        return 3, "incomplete"
    if "deferred" in seen:
        return 0, "passed_with_deferrals" if "passed" in seen else "not_exercised"
    return 0, "passed"


def no_duplicate_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object, refusing one that names a field twice, which readers would resolve differently."""
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate field")
    return record


def _parse(line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(line, object_pairs_hook=no_duplicate_fields)
    except ValueError:
        return None
    if (not isinstance(record, dict) or record.get("version") != RECORD_VERSION
            or not isinstance(record.get("case"), str) or not isinstance(record.get("kind"), str)):
        return None
    return record
