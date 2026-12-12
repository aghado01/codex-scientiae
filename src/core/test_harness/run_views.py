"""Bounded views of a run file: one case, one job's output, or lines matching a search."""

from __future__ import annotations

from typing import Any

from .run_file import RunFile, search_run

_LINE_LIMIT = 240
_TEXT_LIMIT = 4000


def format_case(run: RunFile, text: str, *, limit: int = 20) -> str:
    """Show one case in full, or list the cases matching ``text`` when there are several."""
    cases = run.cases()
    exact = [case for case in cases if case.get("id") == text]
    matches = exact or [case for case in cases if text.casefold() in str(case.get("id")).casefold()]
    if not matches:
        return f"No case matches {text}. Case rows are kept for jobs that did not pass."
    if len(matches) > 1:
        lines = [f"{len(matches)} cases match {text}:"]
        lines.extend(f"  {case.get('outcome'):<7} {case.get('id')}"[:_LINE_LIMIT] for case in matches[:limit])
        if len(matches) > limit:
            lines.append(f"  +{len(matches) - limit} more")
        return "\n".join(lines)
    return _one_case(run, matches[0])


def format_output(run: RunFile, job: str | None, *, limit: int = 20, from_line: int | None = None) -> str:
    """List the jobs with retained output, or show part of one job's: its end, unless ``from_line`` is given."""
    streams = {str(row.get("job") or row.get("suite")): str(row["output_path"])
               for row in run.jobs() if row.get("output_path")}
    if not streams:
        return "This run retained no job output; output is kept for jobs that did not pass."
    if job is None:
        return "\n".join(["Jobs with retained output:", *(f"  {name}" for name in streams)])
    matches = [name for name in streams if name == job] or [name for name in streams if job.casefold() in name.casefold()]
    if len(matches) != 1:
        options = ", ".join(matches or streams)
        return f"{job} matches {len(matches)} jobs with retained output: {options}"
    lines = run.stream(streams[matches[0]]).splitlines()
    start = max(0, len(lines) - limit) if from_line is None else max(0, from_line - 1)
    shown = lines[start:start + limit]
    body = [f"{number:>6} {line}"[:_LINE_LIMIT] for number, line in enumerate(shown, start + 1)]
    return "\n".join([f"Output of {matches[0]}: lines {start + 1} to {start + len(shown)} of {len(lines)}", *body])


def format_search(run: RunFile, text: str, *, limit: int = 20) -> str:
    """Show matching lines with where they came from."""
    matches, omitted = search_run(run, text, limit=limit)
    if not matches:
        return f"No failing case or retained output mentions {text}."
    lines = [f"{match['where']}:{match['line']}: {match['text']}"[:_LINE_LIMIT] for match in matches]
    if omitted:
        lines.append(f"+{omitted} more matches")
    return "\n".join(lines)


def _one_case(run: RunFile, case: dict[str, Any]) -> str:
    lines = [f"{case.get('outcome')}: {case.get('id')}"]
    for label, name in (("job", "job"), ("phase", "phase"), ("exception", "exception"), ("location", "location")):
        if case.get(name):
            lines.append(f"{label}: {case[name]}")
    if case.get("duration_seconds") is not None:
        lines.append(f"time: {case['duration_seconds']:.3f} s")
    if case.get("message"):
        lines.append(f"message: {case['message']}"[:_LINE_LIMIT])
    if case.get("detail") is None:
        return "\n".join(lines)
    record = run.detail(int(case["detail"]))
    if record.get("frames"):
        lines.append("frames: " + " > ".join(record["frames"]))
    if record.get("detail_omitted"):
        lines.append("detail: left out; this job's budget for tracebacks and output was used up")
    if record.get("traceback"):
        lines.extend(["traceback:", _bounded(str(record["traceback"]))])
    for name, content in (record.get("captured") or {}).items():
        if content:
            lines.extend([f"{name}:", _bounded(str(content))])
    return "\n".join(lines)


def _bounded(text: str) -> str:
    """Keep the end of long text, which is where a failure is."""
    return text if len(text) <= _TEXT_LIMIT else f"[{len(text) - _TEXT_LIMIT} earlier characters left out]\n{text[-_TEXT_LIMIT:]}"
