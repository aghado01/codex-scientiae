"""One file per run: job folders compile into a zip, which reads back in parts.

During a run, each job keeps a live folder of evidence. That survives a crash and answers how far a
run got. When an invocation ends, its folders compile into ``<run>.<attempt>.zip`` and are removed:

- ``summary.json``: the verdict and rollups a receipt comes from
- ``plan.json``: what was selected and how it ran
- ``jobs.jsonl``: one row per job
- ``cases.jsonl``: one row per case of each job that did not pass, pointing at its detail
- ``detail/<n>.json``: one failing case's traceback and captured output
- ``streams/<n>.txt``: one job's output that escaped per-case capture

This is protocol ``test-run``, documented in ``docs/core/test-run-format.md``; ``validate_run`` checks a file
against it. A sweep keeps the newest runs in two pools, so focused reruns cannot evict a whole run. It compiles
what a dead controller left first, deletes only files it recognizes, and reports the rest.
"""

from __future__ import annotations

import json
import os
import re
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..batch_engine.rollups import RollupError
from .case_rollups import SUITE_SEVERITY, batch_rollups
from ..batch_engine.files import remove_tree
from .evidence import CASES_FILENAME, OUTPUT_FILENAME, RESULT_FILENAME
from .outcomes import CASE_OUTCOMES, RecordError, aggregate_status, no_duplicate_fields, read_case_records

PROTOCOL = "test-run"
SCHEMA_VERSION = 1
SUMMARY, PLAN, JOBS, CASES = "summary.json", "plan.json", "jobs.jsonl", "cases.jsonl"
DETAIL_LEVELS = ("summary", "failures")
LEDGER = "ledger.jsonl"
_LOCK = ".sweep.lock"
_LOCK_STALE_SECONDS = 600.0
_LEDGER_LIMIT = 1000
RUNNING = "running"
_NO_RESULT = "no result; the controller died before this job finished"
_RUN_FILE = re.compile(r"^(?P<run>[^.]+)\.(?P<attempt>[^.]+)\.zip$")
_DETAIL_FIELDS = ("exception", "location", "frames", "traceback", "captured", "subtests", "durations",
                  "detail_omitted", "detail_error")
_BUNDLE_PATHS = ("report_path", "cases_path")
_NOT_IN_SUMMARY = frozenset({"plan", "results", "kind", "report_path"})
RUN_STATUSES = frozenset({"passed", "passed_with_deferrals", "not_exercised", "not_selected", "failed", "incomplete",
                          "error", "timed_out", "interrupted"})


@dataclass(frozen=True)
class Pools:
    """How many runs of each kind a sweep keeps, and how much a run file holds."""

    whole_runs: int = 16
    focused_runs: int = 4
    detail: str = "failures"


@dataclass(frozen=True)
class Compiled:
    """A compiled run: its file, and its report with paths that point inside the file."""

    path: Path
    report: dict[str, Any]


@dataclass
class Sweep:
    """What a sweep did. ``skipped`` means another sweep held the lock."""

    removed: list[str] = field(default_factory=list)
    salvaged: list[str] = field(default_factory=list)
    unrecognized: list[str] = field(default_factory=list)
    skipped: bool = False


class UnsupportedRun(ValueError):
    """A run file is from another protocol, or from a newer version of this one."""


def compile_run(target: Path, bundles: Sequence[Path], *, detail: str = "failures") -> Compiled:
    """Write the bundles' evidence to ``target`` atomically. The caller removes the bundles."""
    if detail not in DETAIL_LEVELS:
        raise ValueError(f"unsupported detail level: {detail}")
    results = [(bundle, json.loads((bundle / RESULT_FILENAME).read_text(encoding="utf-8")))
               for bundle in bundles if (bundle / RESULT_FILENAME).is_file()]
    if not results:
        raise ValueError("no job evidence to compile")
    report, rows = _report_and_rows(results)
    by_attempt = {str(row.get("attempt_id")): row for row in rows}
    members: dict[str, str] = {}
    case_rows: list[dict[str, Any]] = []
    streams = 0
    for bundle, result in results:
        if result.get("kind") == "test.dispatch":
            continue
        row = by_attempt.get(str(result.get("attempt_id")))
        if row is None:
            continue
        for name in _BUNDLE_PATHS:
            row.pop(name, None)
        row.pop("output_path", None)
        if detail == "summary":
            continue
        output = bundle / OUTPUT_FILENAME
        if output.is_file():
            member = f"streams/{streams}.txt"
            streams += 1
            members[member] = str(output)
            row["output_path"] = member
    for row in rows:
        for name in _BUNDLE_PATHS:
            row.pop(name, None)
    details: list[dict[str, Any]] = []
    if detail != "summary":
        for bundle, result in results:
            row = by_attempt.get(str(result.get("attempt_id")))
            if row is not None and (bundle / CASES_FILENAME).is_file():
                _read_cases(bundle / CASES_FILENAME, row, case_rows, details)
    rollups = report.get("rollups")
    if isinstance(rollups, dict):
        _point_rollups_at_members(rollups, rows)
    summary = {**{key: value for key, value in report.items() if key not in _NOT_IN_SUMMARY},
               "protocol": PROTOCOL, "schema_version": SCHEMA_VERSION, "kind": "test.run",
               "source_kind": report.get("kind"), "detail": detail, "jobs": len(rows)}
    summary.setdefault("exit_code", aggregate_status(str(row.get("status")) for row in rows)[0])
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(SUMMARY, json.dumps(summary, indent=2))
            archive.writestr(PLAN, json.dumps(report.get("plan") or {}, indent=2))
            archive.writestr(JOBS, "".join(json.dumps(row) + "\n" for row in rows))
            if detail != "summary":
                archive.writestr(CASES, "".join(json.dumps(row) + "\n" for row in case_rows))
                for number, record in enumerate(details):
                    archive.writestr(f"detail/{number}.json", json.dumps(record))
                for member, source in members.items():
                    archive.write(source, member)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return Compiled(target, {**report, "results": rows})


def remove_bundles(bundles: Sequence[Path]) -> None:
    """Remove compiled job folders, and their run folder once it is empty."""
    for bundle in bundles:
        remove_tree(bundle)
    for parent in {bundle.parent for bundle in bundles}:
        try:
            parent.rmdir()
        except OSError:
            pass


class RunFile:
    """Read one run file in parts, so a caller never loads more than it asked for."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def summary(self) -> dict[str, Any]:
        summary = json.loads(self._read(SUMMARY))
        version = summary.get("schema_version")
        # Files from before the format was frozen hold version 0 and read the same way.
        if isinstance(version, int) and version >= 1 and summary.get("protocol") != PROTOCOL:
            raise UnsupportedRun(f"{self.path.name} is from protocol {summary.get('protocol')}")
        if not isinstance(version, int) or version > SCHEMA_VERSION:
            raise UnsupportedRun(f"{self.path.name} has schema version {version}; this reads up to {SCHEMA_VERSION}")
        return summary

    def plan(self) -> dict[str, Any]:
        return json.loads(self._read(PLAN))

    def jobs(self) -> list[dict[str, Any]]:
        return _json_lines(self._read(JOBS))

    def cases(self) -> list[dict[str, Any]]:
        return _json_lines(self._read(CASES)) if self._has(CASES) else []

    def detail(self, number: int) -> dict[str, Any]:
        return json.loads(self._read(f"detail/{number}.json"))

    def stream(self, member: str) -> str:
        return self._read(member).decode("utf-8", "replace")

    def details(self) -> Iterator[tuple[int, dict[str, Any]]]:
        with zipfile.ZipFile(self.path) as archive:
            for name in archive.namelist():
                if name.startswith("detail/"):
                    yield int(name[7:-5]), json.loads(archive.read(name))

    def _read(self, member: str) -> bytes:
        with zipfile.ZipFile(self.path) as archive:
            return archive.read(member)

    def _has(self, member: str) -> bool:
        with zipfile.ZipFile(self.path) as archive:
            return member in archive.namelist()


def validate_run(path: Path) -> list[str]:
    """Check a run file against the frozen format and return every problem found. Any language's writer can use this."""
    problems: list[str] = []
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            for member in (SUMMARY, PLAN, JOBS):
                if member not in names:
                    problems.append(f"missing {member}")
            if problems:
                return problems
            summary = json.loads(archive.read(SUMMARY), object_pairs_hook=no_duplicate_fields)
            plan = json.loads(archive.read(PLAN), object_pairs_hook=no_duplicate_fields)
            jobs = _json_lines(archive.read(JOBS), strict=True)
            cases = _json_lines(archive.read(CASES), strict=True) if CASES in names else []
            planned = Counter(_row_key(row) for row in _planned_rows(plan))
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        return [f"unreadable: {error}"]
    if planned and planned != Counter(_row_key(row) for row in jobs):
        problems.append("job rows do not account for each planned job exactly once")
    expected = {"protocol": PROTOCOL, "schema_version": SCHEMA_VERSION, "kind": "test.run"}
    problems.extend(f"summary {key} must be {value}" for key, value in expected.items() if summary.get(key) != value)
    for key in ("run_id", "status", "exit_code", "detail", "jobs"):
        if key not in summary:
            problems.append(f"summary lacks {key}")
    if summary.get("status") not in RUN_STATUSES:
        problems.append(f"unknown run status: {summary.get('status')}")
    if summary.get("detail") not in DETAIL_LEVELS:
        problems.append(f"unknown detail level: {summary.get('detail')}")
    if summary.get("jobs") != len(jobs):
        problems.append(f"summary counts {summary.get('jobs')} jobs but {len(jobs)} rows follow")
    keys = set()
    for row in jobs:
        keys.add(str(row.get("job") or row.get("suite")))
        if "suite" not in row or row.get("status") not in SUITE_SEVERITY:
            problems.append(f"bad job row: {row.get('suite')} {row.get('status')}")
        if row.get("output_path") and row["output_path"] not in names:
            problems.append(f"job output is missing: {row['output_path']}")
    faulted = summary.get("rollup_error") or summary.get("evidence_error") or summary.get("status") == "interrupted"
    if not faulted:
        code, status = aggregate_status(str(row.get("status")) for row in jobs)
        if (summary.get("exit_code"), summary.get("status")) != (code, status):
            problems.append(f"summary says {summary.get('exit_code')} {summary.get('status')}; its jobs say {code} {status}")
    totals = (summary.get("rollups") or {}).get("totals") or {}
    if "tests" in totals and totals["tests"] != sum((row.get("counts") or {}).get("tests", 0) for row in jobs):
        problems.append("rollup totals do not match the job rows")
    pointed = set()
    for case in cases:
        if not case.get("id") or case.get("outcome") not in CASE_OUTCOMES:
            problems.append(f"bad case row: {case.get('id')} {case.get('outcome')}")
        if str(case.get("job")) not in keys:
            problems.append(f"case {case.get('id')} names an unknown job: {case.get('job')}")
        if case.get("detail") is not None:
            pointed.add(f"detail/{case['detail']}.json")
    held = {name for name in names if name.startswith("detail/")}
    problems.extend(f"case points at a missing record: {name}" for name in sorted(pointed - held))
    problems.extend(f"no case points at {name}" for name in sorted(held - pointed))
    return problems


def run_files(evidence_root: Path) -> list[Path]:
    """List run files, newest first."""
    if not evidence_root.is_dir():
        return []
    found = [path for path in evidence_root.iterdir() if _RUN_FILE.match(path.name) and path.is_file()]
    return sorted(found, key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)


def find_run(
    evidence_root: Path, *, run_id: str | None = None, session: str | None = None, dispatch_only: bool = False,
) -> Path | None:
    """Return the newest run file matching a run ID, a session, or a dispatch."""
    for path in run_files(evidence_root):
        match = _RUN_FILE.match(path.name)
        if run_id is not None and (match is None or match.group("run") != run_id):
            continue
        if session is None and not dispatch_only:
            return path
        try:
            summary = RunFile(path).summary()
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
        if session is not None and summary.get("session") != session:
            continue
        if dispatch_only and summary.get("source_kind") != "test.dispatch":
            continue
        return path
    return None


def search_run(run: RunFile, text: str, *, limit: int) -> tuple[list[dict[str, str]], int]:
    """Find lines holding ``text``, ignoring case, in failing cases and job output. Returns matches and how many were left out."""
    needle = text.casefold()
    matches: list[dict[str, str]] = []
    total = 0

    def scan(where: str, content: str) -> None:
        nonlocal total
        for number, line in enumerate(content.splitlines(), 1):
            if needle in line.casefold():
                total += 1
                if len(matches) < limit:
                    matches.append({"where": where, "line": str(number), "text": line.strip()[:240]})

    cases = {row.get("detail"): row for row in run.cases() if row.get("detail") is not None}
    for number, record in run.details():
        case = str((cases.get(number) or {}).get("id", number))
        scan(f"case {case}", str(record.get("message") or ""))
        scan(f"case {case}", str(record.get("traceback") or ""))
        for name, content in (record.get("captured") or {}).items():
            scan(f"case {case} ({name})", str(content))
    for job in run.jobs():
        member = job.get("output_path")
        if member:
            scan(f"output of {job.get('job') or job.get('suite')}", run.stream(str(member)))
    return matches, max(0, total - limit)


def append_ledger(evidence_root: Path, compiled: Compiled) -> None:
    """Add one small row per run. History is optional, so the caller only warns if this fails."""
    report = compiled.report
    totals = (report.get("rollups") or {}).get("totals") or {}
    row = {"file": compiled.path.name, "run_id": report.get("run_id"), "status": report.get("status"),
           "selection": report.get("selection"), "session": report.get("session"), "tests": totals.get("tests"),
           "failed": totals.get("failed"), "errors": totals.get("errors"), "elapsed_seconds": totals.get("elapsed_seconds"),
           "bytes": compiled.path.stat().st_size, "finished_at": time.time()}
    with (evidence_root / LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def sweep_runs(
    evidence_root: Path, *, pools: Pools, is_run_id: Callable[[str], bool], active_runs: Collection[str] = frozenset(),
    retain: bool = True,
) -> Sweep:
    """Compile what dead controllers left, then, with ``retain``, remove the oldest runs beyond each pool."""
    outcome = Sweep()
    if not evidence_root.is_dir():
        return outcome
    lock = evidence_root / _LOCK
    if not _acquire(lock):
        outcome.skipped = True
        return outcome
    try:
        _salvage(evidence_root, pools, is_run_id, active_runs, outcome)
        if retain:
            _apply_pools(evidence_root, pools, is_run_id, outcome)
            _trim_ledger(evidence_root)
    finally:
        lock.unlink(missing_ok=True)
    return outcome


def _report_and_rows(results: Sequence[tuple[Path, dict[str, Any]]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Find the run's report, or make one from the jobs a dead controller left."""
    dispatches = [result for _, result in results if result.get("kind") == "test.dispatch"]
    if dispatches:
        report = dispatches[-1]
        if report.get("status") == RUNNING:
            return _recover_dispatch(report, [result for _, result in results if result.get("kind") != "test.dispatch"])
        return report, [dict(row) for row in report.get("results", ())]
    rows = [_row_from_job(result) for _, result in results]
    if len(results) == 1:
        result = results[0][1]
        code, status = aggregate_status(str(row.get("status", "interrupted")) for row in rows)
        return {**result, "status": status, "exit_code": code, "job_status": result.get("status"),
                "selection": result.get("selection") or "explicit slice", "results": rows}, rows
    statuses = [str(row.get("status", "interrupted")) for row in rows]
    salvaged: dict[str, Any] = {"kind": "test.salvaged", "run_id": results[0][1].get("run_id"),
                                "attempt_id": results[0][1].get("attempt_id"), "status": aggregate_status(statuses)[1],
                                "selection": "salvaged from a run with no surviving controller", "results": rows}
    try:
        salvaged["rollups"] = batch_rollups(rows, {}, elapsed_seconds=None)
    except (RollupError, KeyError, TypeError) as error:
        salvaged["rollup_error"] = str(error)
    return salvaged, rows


def _recover_dispatch(report: Mapping[str, Any], finished: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Account for every planned job of a dispatch whose controller died, using the plan it published first."""
    rows: list[dict[str, Any]] = []
    for planned in _planned_rows(report.get("plan") or {}):
        paths = planned.pop("paths", None)
        if paths is None:
            rows.append(planned)
            continue
        match = next((result for result in finished if _invoked_paths(result)[:len(paths)] == paths), None)
        if match is None:
            rows.append({**planned, "status": "not_run", "reason": _NO_RESULT})
        else:
            row = _row_from_job(match)
            row.pop("job")
            rows.append({**row, **planned})
    recovered: dict[str, Any] = {**report, "status": "interrupted", "exit_code": 3, "results": rows,
                                 "selection": report.get("selection") or "planned run whose controller died"}
    try:
        recovered["rollups"] = batch_rollups(rows, {}, elapsed_seconds=None)
    except (RollupError, KeyError, TypeError) as error:
        recovered["rollup_error"] = str(error)
    return recovered, rows


def _planned_rows(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return the row each planned job must produce, keyed as dispatch keys it, with the paths it runs."""
    planned: list[dict[str, Any]] = []
    for selection in plan.get("selections", ()):
        suite = selection["suite"]["id"]
        if selection["suite"].get("deferred_reason"):
            planned.append({"suite": suite, "status": "deferred", "reason": selection["suite"]["deferred_reason"]})
        elif selection.get("unavailable"):
            planned.append({"suite": suite, "status": "unavailable", "reasons": list(selection["unavailable"])})
        else:
            planned.extend({"suite": suite, **({} if job["id"] == suite else {"job": job["id"]}),
                            "paths": list(job["paths"])} for job in selection.get("jobs", ()))
    return planned


def _row_key(row: Mapping[str, Any]) -> tuple[object, object]:
    return row.get("suite"), row.get("job")


def _invoked_paths(result: Mapping[str, Any]) -> list[str]:
    return list(((result.get("invocation") or {}).get("arguments")) or ())


def _row_from_job(result: Mapping[str, Any]) -> dict[str, Any]:
    keep = ("status", "detail", "reason", "attempt_id", "returncode", "counts", "failures", "failures_omitted",
            "invocation", "elapsed_seconds", "resources", "containment", "in_progress", "capture", "termination")
    return {"suite": str(result.get("project") or "unknown"), "job": str(result.get("attempt_id")),
            **{key: result[key] for key in keep if key in result}}


def _read_cases(path: Path, row: Mapping[str, Any], rows: list[dict[str, Any]], details: list[dict[str, Any]]) -> None:
    """Add a job's case rows, moving each failure's bulky facts to a detail record."""
    try:
        read_case_records(path, failure_limit=0, message_limit=0)
    except RecordError:
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("kind") not in ("case_finished", "collection"):
            continue
        durations = record.get("durations") if isinstance(record.get("durations"), dict) else {}
        case = {"id": record.get("case"), "suite": row.get("suite"), "job": row.get("job") or row.get("suite"),
                "outcome": record.get("outcome"), "phase": record.get("phase"), "message": record.get("message"),
                "exception": record.get("exception"), "location": record.get("location"),
                "duration_seconds": round(sum(durations.values()), 6) if durations else None}
        if record.get("outcome") in ("failed", "error"):
            case["detail"] = len(details)
            details.append({"case": record.get("case"), "message": record.get("message"), "phase": record.get("phase"),
                            **{name: record[name] for name in _DETAIL_FIELDS if name in record}})
        rows.append(case)


def _point_rollups_at_members(rollups: dict[str, Any], rows: Sequence[Mapping[str, Any]]) -> None:
    """Replace folder paths in suite entries, which will not outlive compilation."""
    streams: dict[str, list[str]] = {}
    for row in rows:
        if row.get("output_path"):
            streams.setdefault(str(row["suite"]), []).append(str(row["output_path"]))
    suites = rollups.get("suites")
    for entry in suites.get("entries", ()) if isinstance(suites, dict) else ():
        for name in (*_BUNDLE_PATHS, "output_path"):
            entry.pop(name, None)
        if entry.get("key") in streams:
            entry["output_path"] = streams[entry["key"]][0]


def _json_lines(content: bytes, *, strict: bool = False) -> list[dict[str, Any]]:
    hook = no_duplicate_fields if strict else None
    return [json.loads(line, object_pairs_hook=hook) for line in content.decode("utf-8", "replace").splitlines()
            if line.strip()]


def _acquire(lock: Path) -> bool:
    """Take the sweep lock. One left by a dead sweep expires, so it cannot stop retention for good."""
    for _ in range(2):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime < _LOCK_STALE_SECONDS:
                    return False
                lock.unlink()
            except OSError:
                return False
    return False


def _salvage(
    evidence_root: Path, pools: Pools, is_run_id: Callable[[str], bool], active_runs: Collection[str], outcome: Sweep,
) -> None:
    for run_dir in sorted(path for path in evidence_root.iterdir() if path.is_dir() and not path.is_symlink()):
        if not is_run_id(run_dir.name):
            outcome.unrecognized.append(run_dir.name)
            continue
        if run_dir.name in active_runs:
            continue
        bundles = [path for path in sorted(run_dir.iterdir()) if path.is_dir() and is_run_id(path.name)]
        if not bundles:
            continue
        target = evidence_root / f"{run_dir.name}.{bundles[0].name}.zip"
        try:
            compile_run(target, bundles, detail=pools.detail)
            remove_bundles(bundles)
            outcome.salvaged.append(run_dir.name)
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
            outcome.unrecognized.append(run_dir.name)


def _apply_pools(evidence_root: Path, pools: Pools, is_run_id: Callable[[str], bool], outcome: Sweep) -> None:
    kept = {"whole": 0, "focused": 0}
    limits = {"whole": pools.whole_runs, "focused": pools.focused_runs}
    for path in run_files(evidence_root):
        match = _RUN_FILE.match(path.name)
        if match is None or not is_run_id(match.group("run")) or not is_run_id(match.group("attempt")):
            outcome.unrecognized.append(path.name)
            continue
        try:
            selection = RunFile(path).summary().get("selection")
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            outcome.unrecognized.append(path.name)
            continue
        pool = "focused" if selection else "whole"
        kept[pool] += 1
        if kept[pool] > limits[pool]:
            try:
                path.unlink()
                outcome.removed.append(path.name)
            except OSError:
                pass


def _trim_ledger(evidence_root: Path) -> None:
    ledger = evidence_root / LEDGER
    if not ledger.is_file():
        return
    lines = ledger.read_text(encoding="utf-8").splitlines(keepends=True)
    if len(lines) > _LEDGER_LIMIT:
        temporary = ledger.with_name(f".{LEDGER}.{os.getpid()}.tmp")
        temporary.write_text("".join(lines[-_LEDGER_LIMIT:]), encoding="utf-8")
        os.replace(temporary, ledger)
