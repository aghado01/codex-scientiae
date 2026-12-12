"""What to run again from an earlier dispatch: failing cases where they are known, whole jobs where not."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .outcomes import RecordError, read_case_records
from .run_file import RunFile

_NEVER_STARTED = "not_run"
_NOTHING_TO_RERUN = frozenset({"passed", "partial", "deferred", "unavailable", _NEVER_STARTED})
_TARGETS_CHAR_LIMIT = 8000


@dataclass(frozen=True)
class Rerun:
    """Targets and whole suites to run again, the cases known to fail, and suites that never started."""

    run_id: str
    targets: tuple[str, ...]
    suites: tuple[str, ...]
    failing: tuple[str, ...]
    never_started: tuple[str, ...]

    @property
    def empty(self) -> bool:
        return not self.targets and not self.suites


def rerun_from(report: Mapping[str, Any], root: Path, *, char_limit: int = _TARGETS_CHAR_LIMIT) -> Rerun:
    """Read a dispatch report whose job folders still hold their case records."""
    return _rerun(report, lambda row: _failing_cases(row, root), char_limit)


def rerun_from_run(run: RunFile, *, char_limit: int = _TARGETS_CHAR_LIMIT) -> Rerun:
    """Read a compiled run file."""
    failing: dict[str, list[str]] = {}
    for case in run.cases():
        if case.get("outcome") in ("failed", "error"):
            failing.setdefault(str(case.get("job")), []).append(str(case["id"]))
    report = {"run_id": run.summary().get("run_id"), "results": run.jobs()}
    return _rerun(report, lambda row: tuple(failing.get(str(row.get("job") or row.get("suite")), ())), char_limit)


def _rerun(report: Mapping[str, Any], failing_cases: Callable[[Mapping[str, Any]], tuple[str, ...]], char_limit: int) -> Rerun:
    """Decide what to run again.

    A job that failed with case records narrows to its failing cases. A job that faulted, timed
    out, or was interrupted may not have reached the rest of its tests, so it runs again whole. So
    many targets that a command line could overflow collapse to their files.
    """
    targets: list[str] = []
    suites: list[str] = []
    failing: list[str] = []
    never_started: list[str] = []
    for row in report.get("results", ()):
        status = str(row.get("status"))
        if status == _NEVER_STARTED:
            never_started.append(str(row["suite"]))
        if status in _NOTHING_TO_RERUN:
            continue
        cases = failing_cases(row) if status == "failed" else ()
        if cases:
            targets.extend(cases)
            failing.extend(cases)
            continue
        paths = _job_paths(row)
        if paths and "job" in row:
            targets.extend(paths)
        else:
            suites.append(str(row["suite"]))
    if sum(len(target) + 1 for target in targets) > char_limit:
        targets = list(dict.fromkeys(target.split("::", 1)[0] for target in targets))
    return Rerun(str(report.get("run_id")), tuple(dict.fromkeys(targets)), tuple(dict.fromkeys(suites)),
                 tuple(failing), tuple(dict.fromkeys(never_started)))


def _failing_cases(row: Mapping[str, Any], root: Path) -> tuple[str, ...]:
    if not row.get("cases_path"):
        return ()
    try:
        summary = read_case_records(root / str(row["cases_path"]), failure_limit=0, message_limit=0)
    except (OSError, RecordError):
        return ()
    return tuple(case["id"] for case in summary.rows if case["outcome"] in ("failed", "error"))


def _job_paths(row: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the test paths a job was invoked with, which come before its pytest options."""
    arguments = (row.get("invocation") or {}).get("arguments") or ()
    paths = []
    for argument in arguments:
        if str(argument).startswith("-"):
            break
        paths.append(str(argument))
    return tuple(paths)
