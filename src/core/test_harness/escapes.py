"""Failing tests that a change run on the same working tree did not select.

A change run selects what its changes can affect. When another run on the same tree fails a test
the change run left out, the change run's verdict was incomplete for that tree: an escape. The
failure may predate the change, so an escape says selection skipped a failing test, not that the
change broke it. Escapes are kept in a small ledger, which measures whether selection can be trusted.
"""

from __future__ import annotations

import json
import os
import time
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .run_file import RunFile, run_files

ESCAPES = "escapes.jsonl"
REPORT_LIMIT = 20
_LEDGER_LIMIT = 1000
_CHANGES_SHOWN = 10


def selects(plan: Mapping[str, Any], suite: str, case: str) -> bool:
    """Say whether a plan chose a test: its suite whole, or a target holding it."""
    file = case.split("::", 1)[0]
    for selection in plan.get("selections", ()):
        if selection["suite"]["id"] != suite:
            continue
        targets = selection.get("targets") or ()
        if not targets or any(case == target or case.startswith(f"{target}::") or file == target
                              or file.startswith(f"{target.rstrip('/')}/") for target in targets):
            return True
    return False


def find_escapes(
    plan: Mapping[str, Any], run_id: str, tree: str, failing: Sequence[tuple[str, str, str | None]],
    evidence_root: Path,
) -> list[dict[str, Any]]:
    """Compare a run with earlier runs on the same tree and tier, in whichever direction applies.

    ``failing`` holds this run's failing tests as suite, test ID, and message. A change run is
    checked against earlier runs' failures; any other run's failures are checked against earlier
    change runs. A run whose tree changed while it ran is never compared.
    """
    escapes: dict[tuple[str, str], dict[str, Any]] = {}
    for path in run_files(evidence_root):
        try:
            run = RunFile(path)
            summary = run.summary()
            other = run.plan()
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
        if (summary.get("tree") != tree or summary.get("tree_changed") or summary.get("run_id") == run_id
                or other.get("tier") != plan.get("tier")):
            continue
        earlier = str(summary.get("run_id"))
        failures: Sequence[tuple[str, str, str | None]]
        if plan.get("changes") and not other.get("changes"):
            change_plan, change_run, failing_run, failures = plan, run_id, earlier, _failing(run)
        elif other.get("changes") and not plan.get("changes"):
            change_plan, change_run, failing_run, failures = other, earlier, run_id, failing
        else:
            continue
        for suite, case, message in failures:
            if not selects(change_plan, suite, case):
                changes = list(change_plan["changes"])
                escapes.setdefault((str(change_run), case), {
                    "test": case, "suite": suite, "message": message, "change_run": change_run,
                    "failing_run": failing_run, "tree": tree, "changes": changes[:_CHANGES_SHOWN],
                    "changes_omitted": max(0, len(changes) - _CHANGES_SHOWN), "found_at": time.time(),
                })
    return list(escapes.values())


def record_escapes(evidence_root: Path, escapes: Iterable[Mapping[str, Any]]) -> None:
    """Add escapes the ledger does not already hold, keeping the newest rows."""
    rows = read_escapes(evidence_root)
    held = {(row.get("change_run"), row.get("test")) for row in rows}
    added = [dict(row) for row in escapes if (row.get("change_run"), row.get("test")) not in held]
    if not added:
        return
    kept = [*rows, *added][-_LEDGER_LIMIT:]
    ledger = evidence_root / ESCAPES
    evidence_root.mkdir(parents=True, exist_ok=True)
    temporary = ledger.with_name(f".{ESCAPES}.{os.getpid()}.tmp")
    temporary.write_text("".join(json.dumps(row) + "\n" for row in kept), encoding="utf-8")
    os.replace(temporary, ledger)


def read_escapes(evidence_root: Path) -> list[dict[str, Any]]:
    """Return the ledger's rows, oldest first; a row that does not parse is skipped."""
    ledger = evidence_root / ESCAPES
    if not ledger.is_file():
        return []
    rows = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def format_escapes(rows: Sequence[Mapping[str, Any]], *, limit: int) -> str:
    """Render the newest escapes first, at most ``limit`` of them."""
    if not rows:
        return "escapes: none recorded"
    lines = [f"escapes: {len(rows)} failing {'test' if len(rows) == 1 else 'tests'} that a change run on the same "
             f"tree did not select"]
    for row in list(reversed(rows))[:limit]:
        changes = ", ".join(row.get("changes") or ())
        if row.get("changes_omitted"):
            changes += f", +{row['changes_omitted']} more"
        lines.append(f"  {row.get('test')}: failed in run {row.get('failing_run')}; change run "
                     f"{row.get('change_run')} changed {changes}")
    if len(rows) > limit:
        lines.append(f"  {len(rows) - limit} more; raise --limit or use --json")
    return "\n".join(lines)


def _failing(run: RunFile) -> list[tuple[str, str, str | None]]:
    """Read a run file's failing tests, from its case rows or, without them, from its job rows."""
    found = [(str(row.get("suite")), str(row["id"]), row.get("message")) for row in run.cases()
             if row.get("outcome") in ("failed", "error") and row.get("id")]
    if found:
        return found
    return [(str(job.get("suite")), str(failure["case"]), failure.get("message")) for job in run.jobs()
            for failure in job.get("failures") or () if failure.get("case")]
