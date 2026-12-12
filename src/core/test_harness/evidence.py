"""Test evidence bundles: atomic publication and age-based retention.

A bundle directory holds ``result.json`` and, for some outcomes, ``cases.jsonl``. An evidence
root holds run directories of attempt bundles. Callers choose the root and recognize run names.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..batch_engine.files import remove_tree

RESULT_FILENAME = "result.json"
CASES_FILENAME = "cases.jsonl"
OUTPUT_FILENAME = "output.txt"
EVIDENCE_PROTOCOL: Mapping[str, object] = {"protocol": "test-evidence", "schema_version": 1}
_ROOT_BOOKKEEPING = frozenset({"ledger.jsonl", "escapes.jsonl", ".sweep.lock"})


def write_evidence(
    bundle: Path, payload: Mapping[str, object], cases_source: Path | None = None, output_source: Path | None = None,
) -> Path:
    """Atomically write ``result.json``, tagged with ``EVIDENCE_PROTOCOL``, and, when their sources exist, copies
    of case records and child output."""
    payload = {**EVIDENCE_PROTOCOL, **payload}
    bundle.mkdir(parents=True, exist_ok=True)
    for source, name in ((cases_source, CASES_FILENAME), (output_source, OUTPUT_FILENAME)):
        if source is not None and source.is_file():
            temp_copy = bundle / f".{name}.{os.getpid()}.tmp"
            with temp_copy.open("wb") as handle:
                handle.write(source.read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_copy, bundle / name)
    result_path = bundle / RESULT_FILENAME
    temp_result = bundle / f".{RESULT_FILENAME}.{os.getpid()}.tmp"
    with temp_result.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_result, result_path)
    return result_path


def repository_relative(path: str | os.PathLike[str], repository: str | os.PathLike[str]) -> str:
    """Return a POSIX path relative to ``repository``, or ``path`` unchanged when it lies outside."""
    candidate = Path(path)
    try:
        return candidate.relative_to(repository).as_posix()
    except ValueError:
        return str(candidate)


@dataclass(frozen=True)
class EvidenceRun:
    """One run directory under an evidence root and its prune disposition."""

    run_id: str
    path: Path
    attempts: int
    bytes: int
    updated_at: datetime | None
    disposition: str

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "path": str(self.path),
            "attempts": self.attempts,
            "bytes": self.bytes,
            "updated_at": self.updated_at.isoformat() if self.updated_at is not None else None,
            "disposition": self.disposition,
        }


def prune_evidence(
    evidence_root: Path,
    *,
    older_than: timedelta,
    keep_latest: int,
    is_run_id: Callable[[str], bool],
    active_runs: Collection[str] = frozenset(),
    apply: bool = False,
    now: datetime | None = None,
) -> list[EvidenceRun]:
    """Preview or remove whole evidence runs older than ``older_than`` beyond the newest ``keep_latest``.

    Returns the removal candidates (``remove``) and the entries kept for inspection:
    ``active`` for a run in ``active_runs``, ``incomplete`` when an attempt lacks
    ``result.json``, and ``unrecognized`` for anything that is not a run directory of
    attempt directories, or a compiled ``<run>.<attempt>.zip``, named as ``is_run_id``
    accepts. Links and junctions are never followed or removed.
    """
    if older_than.total_seconds() <= 0:
        raise ValueError("evidence age must be positive")
    if keep_latest < 0:
        raise ValueError("the number of newest runs to keep must not be negative")
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError("prune comparison time must include a timezone")
    cutoff = instant.astimezone(timezone.utc) - older_than
    if not evidence_root.is_dir():
        return []
    complete: list[EvidenceRun] = []
    held: list[EvidenceRun] = []
    for run_path in sorted(evidence_root.iterdir(), key=lambda candidate: candidate.name):
        if run_path.name in _ROOT_BOOKKEEPING:
            continue
        entry = _evidence_run(run_path, is_run_id)
        if entry.disposition != "complete":
            held.append(entry)
        elif entry.run_id in active_runs:
            held.append(replace(entry, disposition="active"))
        else:
            complete.append(entry)
    complete.sort(key=lambda entry: entry.updated_at or cutoff, reverse=True)
    candidates = [
        replace(entry, disposition="remove") for entry in complete[keep_latest:]
        if entry.updated_at is not None and entry.updated_at <= cutoff
    ]
    if apply:
        for candidate in candidates:
            # Revalidate structure and confinement immediately before deletion.
            if (candidate.path.parent.resolve() == evidence_root.resolve()
                    and _evidence_run(candidate.path, is_run_id).disposition == "complete"):
                try:
                    if candidate.path.is_file():
                        candidate.path.unlink()
                    else:
                        remove_tree(candidate.path)
                except FileNotFoundError:
                    continue
    return candidates + held


def _evidence_run(run_path: Path, is_run_id: Callable[[str], bool]) -> EvidenceRun:
    """Describe one evidence run directory without following links."""
    unrecognized = EvidenceRun(run_path.name, run_path, 0, 0, None, "unrecognized")
    if run_path.is_file() and not run_path.is_symlink() and run_path.suffix == ".zip":
        run_name, _, attempt_name = run_path.stem.partition(".")
        if not is_run_id(run_name) or not is_run_id(attempt_name):
            return unrecognized
        info = run_path.stat()
        return EvidenceRun(run_name, run_path, 1, info.st_size, datetime.fromtimestamp(info.st_mtime, timezone.utc), "complete")
    if not _is_plain_directory(run_path) or not is_run_id(run_path.name):
        return unrecognized
    attempts = size = 0
    newest: datetime | None = None
    incomplete = False
    for attempt in run_path.iterdir():
        if not _is_plain_directory(attempt) or not is_run_id(attempt.name):
            return unrecognized
        attempts += 1
        if not (attempt / RESULT_FILENAME).is_file():
            incomplete = True
        for item in attempt.iterdir():
            if item.is_symlink() or item.is_junction() or not item.is_file():
                return unrecognized
            info = item.stat()
            size += info.st_size
            if item.name == RESULT_FILENAME:
                modified = datetime.fromtimestamp(info.st_mtime, timezone.utc)
                newest = modified if newest is None or modified > newest else newest
    disposition = "incomplete" if incomplete or attempts == 0 else "complete"
    return EvidenceRun(run_path.name, run_path, attempts, size, newest, disposition)


def _is_plain_directory(path: Path) -> bool:
    return not path.is_symlink() and not path.is_junction() and path.is_dir()
