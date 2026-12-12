"""Test rollups: axes over case rows, totals over suite rows, and bounded renderings of both."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ..batch_engine.rollups import Axis, Bounds, Row, bounded, limited, reconcile, rollup, unavailable

CASE_SEVERITY = ("error", "failed", "skipped", "passed")
SUITE_SEVERITY = ("error", "timed_out", "interrupted", "failed", "unavailable", "unverified", "partial",
                  "not_run", "passed", "deferred")
CASE_AXES = ("causes", "locations", "files", "phases", "skips", "slowest", "warnings")
AXES = ("suites", *CASE_AXES, "surfaces", "change")
RECEIPT_LIMIT = 768
OVERVIEW_LIMIT = 4096
_NEVER_RAN = frozenset({"deferred", "not_run", "unavailable"})
_LINE_LIMIT = 160
_CAUSE_KEY_MINIMUM = 24
_SLOWEST_LIMIT = 50
_MORE_NOTE_SIZE = 20
_NOT_RECORDED = {
    "surfaces": ("Which promises are at risk?", "no surfaces are declared"),
    "change": ("Did my fix work?", "only a rerun of failures compares with an earlier run"),
}
_CAUSES_BASIS = "exception type and normalized first message line"
_SLOWEST_QUESTION = "Where did the time go?"
_WARNINGS_QUESTION = "What noise is building up?"
_VOLATILE = (
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<id>"),
    (re.compile(r"(?:\b[A-Za-z]:)?[\\/][^\s'\"]*[\\/][^\s'\"]+"), "<path>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<addr>"),
    (re.compile(r"\b\d+(?:\.\d+)?\b"), "<n>"),
)


def normalize_message(message: str | None) -> str:
    """Replace paths, identifiers, addresses, and numbers so one problem keeps one key."""
    text = (message or "").strip()
    for pattern, replacement in _VOLATILE:
        text = pattern.sub(replacement, text)
    return text or "(no message)"


def suite_rollups(
    rows: Sequence[Row], counts: Mapping[str, int], *, in_progress: int, elapsed_seconds: float | None,
    warnings: Sequence[Row] = (), warnings_omitted: int = 0, bounds: Bounds = Bounds(),
) -> dict[str, Any]:
    """Roll up one suite's case rows and warnings, reconciling every axis with its counts."""
    totals = _totals([counts], in_progress=in_progress, elapsed_seconds=elapsed_seconds)
    totals["warnings"] = len(warnings) + warnings_omitted
    return {
        "totals": totals,
        "suites": unavailable("Which suite, and how did it end?", "this report covers one suite"),
        **_case_axes(rows, [counts], missing=(), bounds=bounds, warnings=warnings, warnings_omitted=warnings_omitted),
        **_not_recorded(),
    }


def batch_rollups(
    results: Sequence[Mapping[str, Any]], cases: Mapping[str, Sequence[Row]], *, elapsed_seconds: float | None,
    workers: int | None = None, previous_failures: Sequence[str] = (), warnings: Sequence[Row] = (),
    warnings_omitted: int = 0, bounds: Bounds = Bounds(),
) -> dict[str, Any]:
    """Roll up dispatch rows and the case rows of the jobs that returned them, keyed by job.

    A suite split into several jobs has one row per job and one entry under ``suites``. Jobs that
    ran without returning case rows are named under ``without_records``, and the case axes cover
    only the others. ``previous_failures`` lets a rerun report what its fix changed.
    """
    owners = {_job_key(row): str(row["suite"]) for row in results}
    rows = [{**row, "owner": owners.get(job, job)} for job, job_rows in cases.items() for row in job_rows]
    missing = [_job_key(row) for row in results if _job_key(row) not in cases and row["status"] not in _NEVER_RAN]
    suites = _suites(results, bounds)
    totals = _totals(
        [row.get("counts") or {} for row in results],
        in_progress=sum(len(row.get("in_progress") or ()) for row in results),
        elapsed_seconds=elapsed_seconds, statuses=_suite_statuses(results), missing=missing,
    )
    totals.update(jobs=len(results), workers=workers, warnings=len(warnings) + warnings_omitted,
                  job_seconds=round(sum(row.get("elapsed_seconds") or 0 for row in results), 3))
    return {
        "totals": totals,
        "suites": suites,
        **_case_axes(rows, [row.get("counts") or {} for row in results if _job_key(row) in cases],
                     missing=missing, bounds=bounds, warnings=warnings, warnings_omitted=warnings_omitted),
        **_not_recorded(),
        **({"change": _change(previous_failures, rows, bounds)} if previous_failures else {}),
    }


def _change(previous: Sequence[str], rows: Sequence[Row], bounds: Bounds) -> dict[str, Any]:
    """Compare a rerun with the failures it was asked to retry."""
    current = {row["id"]: row for row in rows}
    labels = {"passed": "fixed", "failed": "still failing", "error": "still failing", "skipped": "now skipped"}
    changes = []
    for case in previous:
        row = current.get(case)
        outcome = str(row["outcome"]) if row is not None else "not_rerun"
        changes.append({"id": case, "outcome": outcome, "change": labels.get(outcome, "not rerun")})
    return rollup(changes, Axis(_NOT_RECORDED["change"][0], lambda row: row["change"]),
                  severity=("error", "failed", "not_rerun", "skipped", "passed"), bounds=bounds)


def format_receipt(report: Mapping[str, Any], *, handle: str, limit: int = RECEIPT_LIMIT) -> str:
    """Render at most ``limit`` characters: the verdict and totals, then problems while they fit, then ``handle``."""
    head = _verdict(report)
    budget = limit - sum(len(line) + 1 for line in (*head, handle))
    rollups = report.get("rollups") or {}
    extras = [*_problems(report), *_escapes(report), *_changed_lines(report), *_changes(rollups),
              *_abnormal_suites(rollups), *_top_causes(rollups)]
    lines = list(head)
    for index, line in enumerate(extras):
        if len(line) + 1 + _MORE_NOTE_SIZE > budget:
            lines.append(f"  +{len(extras) - index} more")
            break
        lines.append(line)
        budget -= len(line) + 1
    return "\n".join((*lines, handle))


def format_overview(report: Mapping[str, Any], *, per_axis: int = 5) -> str:
    """Render the verdict and the top entries of every rollup that has any."""
    lines = [*_verdict(report), *_problems(report), *_escapes(report), *_changed_lines(report)]
    rollups = report.get("rollups") or {}
    for axis in ("change", "causes", "locations", "suites", "files", "phases", "skips", "warnings", "slowest"):
        summary = rollups.get(axis) or {}
        if not summary.get("available") or not summary["entries"]:
            continue
        entries = summary["entries"]
        section = [f"{axis} ({len(entries) + summary['omitted']})"]
        section.extend(_clip(f"  {_entry_line(axis, entry)}") for entry in entries[:per_axis])
        hidden = len(entries) + summary["omitted"] - per_axis
        if hidden > 0:
            section.append(f"  +{hidden} more")
        if sum(len(line) + 1 for line in (*lines, *section)) > OVERVIEW_LIMIT:
            lines.append(f"{axis} not shown; use --rollup {axis}")
            continue
        lines.extend(section)
    slowest = _slowest_suite(rollups)
    if slowest:
        lines.append(slowest)
    return "\n".join(lines)


def format_rollup(report: Mapping[str, Any], axis: str, *, limit: int = 20) -> str:
    """Render one rollup with each entry's sampled IDs and details."""
    summary = (report.get("rollups") or {}).get(axis)
    if summary is None:
        return f"{axis}: not available: this report does not hold it"
    if not summary.get("available"):
        return f"{axis}: not available: {summary['reason']}"
    shown = limited(summary, limit)
    lines = [f"{axis}: {summary['question']}", f"{summary['total']} rows"]
    if summary.get("missing"):
        lines.append(f"no case records from: {', '.join(summary['missing'])}")
    if summary.get("basis"):
        lines.append(f"grouped by {summary['basis']}")
    for entry in shown["entries"]:
        lines.append(_clip(f"  {_entry_line(axis, entry)}"))
        if entry.get("output_path"):
            lines.append(_clip(f"    output: --output {entry['key']}"))
        lines.extend(_clip(f"    {name}") for name in (*entry.get("locations", ()), *entry.get("samples", ()),
                                                           *entry.get("details", ())))
        hidden = entry.get("samples_omitted", 0) + entry.get("details_omitted", 0) + entry.get("locations_omitted", 0)
        if hidden:
            lines.append(f"    +{hidden} more")
    if shown["omitted"]:
        lines.append(f"  +{shown['omitted']} more entries, {shown['omitted_count']} rows")
    return "\n".join(lines)


def _case_axes(
    rows: Sequence[Row], counts: Iterable[Mapping[str, int]], *, missing: Sequence[str], bounds: Bounds,
    warnings: Sequence[Row] = (), warnings_omitted: int = 0,
) -> dict[str, Any]:
    axes = {
        "causes": Axis("How many distinct problems are there?",
                       lambda row: _cause_key(row) if _is_failing(row) else None,
                       detail=lambda row: row.get("message") or None, location=lambda row: row.get("location")),
        "locations": Axis("What do I open?",
                          lambda row: (row.get("location") or "(no location)") if _is_failing(row) else None,
                          detail=lambda row: row.get("message") or None),
        "files": Axis("Where are failures concentrated?", lambda row: row["id"].split("::", 1)[0] or "(session)",
                      seconds=lambda row: row.get("duration_seconds") or 0.0),
        "phases": Axis("Is it the tests or the fixtures?",
                       lambda row: (row.get("phase") or "unknown") if _is_failing(row) else None),
        "skips": Axis("What did not really get tested?",
                      lambda row: _skip_reason(row) if row["outcome"] == "skipped" else None),
    }
    counted = list(counts)
    if not counted:
        reason = "no suite returned case records"
        return {
            **{name: unavailable(axis.question, reason) for name, axis in axes.items()},
            "slowest": unavailable(_SLOWEST_QUESTION, reason), "warnings": unavailable(_WARNINGS_QUESTION, reason),
        }
    failing = sum(count.get("failures", 0) + count.get("errors", 0) for count in counted)
    expected = {
        "causes": failing, "locations": failing, "phases": failing,
        "files": sum(count.get("tests", 0) for count in counted),
        "skips": sum(count.get("skipped", 0) for count in counted),
    }
    summaries: dict[str, Any] = {}
    for name, axis in axes.items():
        summary = rollup(rows, axis, severity=CASE_SEVERITY, bounds=bounds)
        reconcile(name, summary, expected[name])
        summaries[name] = {**summary, **({"missing": list(missing)} if missing else {})}
    summaries["causes"]["basis"] = _CAUSES_BASIS
    summaries["slowest"] = _slowest(rows, expected["files"], bounds)
    summaries["warnings"] = _warnings(warnings, warnings_omitted, bounds)
    return summaries


def _cause_key(row: Row) -> str:
    """Group by exception type and normalized message, which the type usually already leads."""
    message = normalize_message(row.get("message"))
    exception = row.get("exception")
    return f"{exception}: {message}" if exception and str(exception) not in message else message


def _slowest(rows: Sequence[Row], expected: int, bounds: Bounds) -> dict[str, Any]:
    """Rank cases by time; records without durations cannot say where it went."""
    if not any(row.get("duration_seconds") is not None for row in rows):
        return unavailable(_SLOWEST_QUESTION, "case records hold no durations")
    entries = [{"key": str(row["id"]), "count": 1, "seconds": row.get("duration_seconds") or 0.0,
                **({"durations": row["durations"]} if row.get("durations") else {})} for row in rows]
    summary = bounded(_SLOWEST_QUESTION, entries, order=lambda entry: (-entry["seconds"], entry["key"]),
                      limit=min(bounds.entries, _SLOWEST_LIMIT))
    reconcile("slowest", summary, expected)
    return {**summary, "seconds": round(sum(entry["seconds"] for entry in entries), 3)}


def _warnings(warnings: Sequence[Row], omitted: int, bounds: Bounds) -> dict[str, Any]:
    axis = Axis(_WARNINGS_QUESTION, lambda row: f"{row.get('category')}: {normalize_message(row.get('message'))}",
                detail=lambda row: row.get("message") or None, location=lambda row: row.get("location"))
    summary = rollup(warnings, axis, severity=("warning", "none"), bounds=bounds)
    return {**summary, **({"occurrences_omitted": omitted} if omitted else {})}


def _is_failing(row: Row) -> bool:
    return row["outcome"] in ("error", "failed")


def _skip_reason(row: Row) -> str:
    return str(row.get("message") or "").removeprefix("Skipped: ").strip() or "(no reason)"


def _totals(
    counts: Iterable[Mapping[str, int]], *, in_progress: int, elapsed_seconds: float | None,
    statuses: Mapping[str, int] | None = None, missing: Sequence[str] = (),
) -> dict[str, Any]:
    counted = list(counts)
    tests, failed, errors, skipped = (sum(count.get(key, 0) for count in counted)
                                      for key in ("tests", "failures", "errors", "skipped"))
    totals: dict[str, Any] = {
        "tests": tests, "passed": tests - failed - errors - skipped, "failed": failed, "errors": errors,
        "skipped": skipped, "in_progress": in_progress, "not_started": None,
        "not_started_reason": "collected tests are not recorded before they run",
        "elapsed_seconds": elapsed_seconds,
    }
    if statuses is not None:
        totals["suites"] = {name: statuses[name] for name in sorted(statuses, key=_suite_rank)}
    if missing:
        totals["without_records"] = list(missing)
    return totals


def _job_key(row: Mapping[str, Any]) -> str:
    return str(row.get("job") or row["suite"])


def _by_suite(results: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in results:
        groups.setdefault(str(row["suite"]), []).append(row)
    return groups


def _worst(members: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    return min(members, key=lambda row: _suite_rank(str(row["status"])))


def _suite_statuses(results: Sequence[Mapping[str, Any]]) -> Counter[str]:
    return Counter(str(_worst(members)["status"]) for members in _by_suite(results).values())


def _suites(results: Sequence[Mapping[str, Any]], bounds: Bounds) -> dict[str, Any]:
    total_seconds = sum(row.get("elapsed_seconds") or 0 for row in results)
    entries = []
    for suite, members in _by_suite(results).items():
        worst = _worst(members)
        counts: Counter[str] = Counter()
        for row in members:
            counts.update(row.get("counts") or {})
        entry: dict[str, Any] = {"key": suite, "status": str(worst["status"]),
                                 "count": counts.get("tests", 0), "counts": dict(counts)}
        if len(members) > 1:
            entry["jobs"] = len(members)
        seconds = round(sum(row.get("elapsed_seconds") or 0 for row in members), 3)
        if seconds:
            entry["elapsed_seconds"] = seconds
            entry["share"] = round(seconds / total_seconds, 3)
        running = [case for row in members for case in row.get("in_progress") or ()]
        if running:
            entry["in_progress"] = running
        explanations = () if worst["status"] == "passed" else ("detail", "reason", "reasons")
        for name in (*explanations, "report_path", "cases_path", "output_path"):
            if worst.get(name):
                entry[name] = worst[name]
        entries.append(entry)

    def order(entry: dict[str, Any]) -> tuple[int, int, str]:
        counts = entry["counts"]
        return _suite_rank(entry["status"]), -(counts.get("failures", 0) + counts.get("errors", 0)), entry["key"]

    return bounded("Which suite, and how did it end?", entries, order=order, limit=bounds.entries)


def _suite_rank(status: str) -> int:
    return SUITE_SEVERITY.index(status) if status in SUITE_SEVERITY else len(SUITE_SEVERITY)


def _not_recorded() -> dict[str, Any]:
    return {name: unavailable(question, reason) for name, (question, reason) in _NOT_RECORDED.items()}


def _verdict(report: Mapping[str, Any]) -> list[str]:
    status = str(report.get("status", "unknown"))
    totals = (report.get("rollups") or {}).get("totals")
    if totals is None:
        return [f"{status}: rollups unavailable"]
    suites = totals.get("suites") or {}
    ran = sum(count for name, count in suites.items() if name not in _NEVER_RAN)
    scope = f" in {_count(ran, 'suite')}" if suites else ""
    elapsed = totals.get("elapsed_seconds")
    time = f", {elapsed:.1f} s" if elapsed is not None else ""
    if (totals.get("workers") or 0) > 1:
        time += f", {totals['workers']} workers"
    outcomes = [f"{totals['passed']} passed", f"{totals['failed']} failed", _count(totals["errors"], "error"),
                f"{totals['skipped']} skipped"]
    if totals.get("in_progress"):
        outcomes.append(f"{totals['in_progress']} in progress")
    notes = [f"{count} {name}" for name, count in suites.items() if name in _NEVER_RAN]
    if totals.get("warnings"):
        notes.append(_count(totals["warnings"], "warning"))
    if totals.get("without_records"):
        notes.append(f"no case records from {', '.join(totals['without_records'])}")
    tail = f"; {', '.join(notes)}" if notes else ""
    lines = [f"{status}: {_count(totals['tests'], 'test')}{scope}{time}", _clip(f"  {', '.join(outcomes)}{tail}")]
    if report.get("selection"):
        lines.append(_clip(f"  selected: {report['selection']}"))
    return lines


def _problems(report: Mapping[str, Any]) -> list[str]:
    return [_clip(f"  {label}: {report[key]}") for key, label in (("rollup_error", "rollup fault"),
                                                                  ("evidence_error", "evidence fault"))
            if report.get(key)]


def _escapes(report: Mapping[str, Any]) -> list[str]:
    """Name failing tests that a change run on the same tree did not select."""
    escapes = report.get("escapes") or ()
    if not escapes:
        return []
    count = len(escapes) + int(report.get("escapes_omitted") or 0)
    runs = sorted({str(escape.get("change_run")) for escape in escapes})
    tests = ", ".join(str(escape.get("test")) for escape in escapes)
    noun = "test" if count == 1 else "tests"
    return [_clip(f"  escapes: {count} failing {noun} that change run {', '.join(runs)} on this tree did not select: "
                  f"{tests}")]


def _changed_lines(report: Mapping[str, Any]) -> list[str]:
    """Say how many changed lines the selected tests ran, and where the rest are."""
    summary = report.get("changed_lines")
    if not isinstance(summary, Mapping):
        return []
    if not summary.get("lines"):
        reasons = "; ".join(summary.get("unavailable") or ()) or "no changed Python lines hold code"
        return [_clip(f"  changed lines not checked: {reasons}")]
    line = f"  changed lines: {summary['ran']} of {summary['lines']} ran"
    if summary.get("before_recording"):
        line += f", {summary['before_recording']} more loaded before recording"
    missed = [f"{entry['path']}:{entry['not_run']}" for entry in summary.get("files", ()) if entry.get("not_run")]
    return [_clip(f"{line}; not run: {', '.join(missed)}" if missed else line)]


def _changes(rollups: Mapping[str, Any]) -> list[str]:
    summary = rollups.get("change") or {}
    if not summary.get("available"):
        return []
    return ["  " + ", ".join(f"{entry['count']} {entry['key']}" for entry in summary["entries"])]


def _abnormal_suites(rollups: Mapping[str, Any]) -> list[str]:
    summary = rollups.get("suites") or {}
    if not summary.get("available"):
        return []
    return [_clip(f"  {_suite_line(entry)}") for entry in summary["entries"]
            if entry["status"] not in ("passed", "deferred")]


def _top_causes(rollups: Mapping[str, Any]) -> list[str]:
    summary = rollups.get("causes") or {}
    if not summary.get("available"):
        return []
    lines = [_cause_line(entry) for entry in summary["entries"]]
    return [*lines, f"  +{summary['omitted']} more causes"] if summary["omitted"] else lines


def _cause_line(entry: Mapping[str, Any]) -> str:
    """Keep the sampled case whole, since it is what to open, and let the message give way."""
    place = entry["locations"][0] if entry.get("locations") else ""
    tail = "  ".join(filter(None, (place, entry["samples"][0])))
    room = max(_CAUSE_KEY_MINIMUM, _LINE_LIMIT - len(tail) - 10)
    return _clip(f"  {entry['count']:>5} {entry['key'][:room]}  {tail}")


def _entry_line(axis: str, entry: Mapping[str, Any]) -> str:
    if axis == "suites":
        return _suite_line(entry)
    if axis == "slowest":
        return f"{entry['seconds']:>8.2f} s {entry['key']}"
    unhealthy = [f"{count} {name}" for name, count in entry.get("outcomes", {}).items()
                 if name not in (CASE_SEVERITY[-1], "warning")]
    state = f" ({', '.join(unhealthy)})" if unhealthy else ""
    time = f", {entry['seconds']:.1f} s" if entry.get("seconds") else ""
    place = f" at {entry['locations'][0]}" if entry.get("locations") else ""
    return f"{entry['count']:>5} {entry['key']}{state}{time}{place}"


def _suite_line(entry: Mapping[str, Any]) -> str:
    counts = entry.get("counts") or {}
    pieces = [_count(counts["tests"], "test")] if counts.get("tests") else []
    pieces.extend(_count(counts[key], noun) for key, noun in (("failures", "failure"), ("errors", "error"))
                  if counts.get(key))
    if counts.get("skipped"):
        pieces.append(f"{counts['skipped']} skipped")
    if entry.get("elapsed_seconds"):
        pieces.append(f"{entry['elapsed_seconds']:.1f} s")
    why = entry.get("detail") or entry.get("reason") or "; ".join(entry.get("reasons") or ())
    if why:
        pieces.append(str(why))
    if entry.get("in_progress"):
        pieces.append(f"in progress: {', '.join(entry['in_progress'])}")
    return f"{entry['status']} {entry['key']}: {', '.join(pieces) or 'no tests recorded'}"


def _slowest_suite(rollups: Mapping[str, Any]) -> str | None:
    summary = rollups.get("suites") or {}
    timed = [entry for entry in summary.get("entries", ()) if entry.get("elapsed_seconds")]
    if not timed:
        return None
    slowest = max(timed, key=lambda entry: (entry["elapsed_seconds"], entry["key"]))
    share = f", {slowest['share']:.0%} of job time" if "share" in slowest else ""
    return f"slowest {slowest['key']}: {slowest['elapsed_seconds']:.1f} s{share}"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _clip(line: str) -> str:
    return line if len(line) <= _LINE_LIMIT else f"{line[:_LINE_LIMIT - 3]}..."
