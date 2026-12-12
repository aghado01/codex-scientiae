"""Bounded aggregations of result rows along named axes.

Rows are mappings with ``id`` and ``outcome``, and optionally ``owner``; this module does not
know what they describe. A rollup holds its total, at most ``Bounds.entries`` entries ordered by
severity, count, and key, and the entries and rows it left out. ``unavailable`` names a rollup
that could not be computed, so a missing input never reads as zero.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

Row = Mapping[str, Any]


class RollupError(ValueError):
    """A rollup does not reconcile with the totals it summarizes."""


@dataclass(frozen=True)
class Axis:
    """One grouping of rows; ``key`` returns ``None`` for a row off the axis.

    ``detail`` and ``location`` name distinct facts an entry keeps, so that grouping cannot hide a
    separate problem. ``seconds`` adds up time per entry.
    """

    question: str
    key: Callable[[Row], str | None]
    detail: Callable[[Row], str | None] | None = None
    location: Callable[[Row], str | None] | None = None
    seconds: Callable[[Row], float] | None = None


@dataclass(frozen=True)
class Bounds:
    """The retained entries per rollup, and the sampled IDs and details per entry."""

    entries: int = 200
    samples: int = 5
    details: int = 3


def rollup(rows: Iterable[Row], axis: Axis, *, severity: Sequence[str], bounds: Bounds = Bounds()) -> dict[str, Any]:
    """Group rows along ``axis``. ``severity`` lists outcomes worst first; its last outcome is not sampled."""
    groups: dict[str, list[Row]] = {}
    for row in rows:
        key = axis.key(row)
        if key is not None:
            groups.setdefault(key, []).append(row)
    entries = [_entry(key, members, axis, severity, bounds) for key, members in groups.items()]

    def order(entry: Mapping[str, Any]) -> tuple[int, int, str]:
        worst = next(iter(entry["outcomes"]))
        return severity.index(worst), -entry["outcomes"][worst], entry["key"]

    return bounded(axis.question, entries, order=order, limit=bounds.entries)


def bounded(
    question: str, entries: Iterable[dict[str, Any]], *, order: Callable[[dict[str, Any]], Any], limit: int,
) -> dict[str, Any]:
    """Order entries that each have a ``count`` and keep at most ``limit``, recording what was left out."""
    ordered = sorted(entries, key=order)
    return {
        "question": question, "available": True, "total": sum(entry["count"] for entry in ordered),
        "entries": ordered[:limit], "omitted": max(0, len(ordered) - limit),
        "omitted_count": sum(entry["count"] for entry in ordered[limit:]),
    }


def limited(summary: Mapping[str, Any], limit: int) -> dict[str, Any]:
    """Return a copy of a rollup holding at most ``limit`` of its retained entries."""
    if not summary.get("available"):
        return dict(summary)
    entries = summary["entries"]
    return {
        **summary, "entries": entries[:limit], "omitted": summary["omitted"] + max(0, len(entries) - limit),
        "omitted_count": summary["omitted_count"] + sum(entry["count"] for entry in entries[limit:]),
    }


def unavailable(question: str, reason: str) -> dict[str, Any]:
    """Name a rollup that could not be computed and why."""
    return {"question": question, "available": False, "reason": reason}


def reconcile(name: str, summary: Mapping[str, Any], expected: int) -> None:
    """Raise ``RollupError`` unless a rollup's rows add up to the independently counted total."""
    counted = sum(entry["count"] for entry in summary["entries"]) + summary["omitted_count"]
    if counted != expected:
        raise RollupError(f"{name} rollup counts {counted} rows, totals say {expected}")


def _entry(key: str, members: Sequence[Row], axis: Axis, severity: Sequence[str], bounds: Bounds) -> dict[str, Any]:
    counts = Counter(str(row["outcome"]) for row in members)
    unknown = sorted(set(counts) - set(severity))
    if unknown:
        raise RollupError(f"unknown outcomes on {key}: {', '.join(unknown)}")
    entry: dict[str, Any] = {
        "key": key, "count": len(members), "outcomes": {name: counts[name] for name in severity if counts[name]},
    }
    owners = sorted({str(row["owner"]) for row in members if row.get("owner")})
    if owners:
        entry["owners"] = owners
    flagged = sorted((row for row in members if row["outcome"] != severity[-1]),
                     key=lambda row: (severity.index(str(row["outcome"])), str(row["id"])))
    if flagged:
        entry["samples"] = [str(row["id"]) for row in flagged[:bounds.samples]]
        entry["samples_omitted"] = max(0, len(flagged) - bounds.samples)
    if axis.detail is not None:
        details = sorted({text for row in members if (text := axis.detail(row))})
        if details:
            entry["details"] = details[:bounds.details]
            entry["details_omitted"] = max(0, len(details) - bounds.details)
    if axis.location is not None:
        places = sorted({text for row in members if (text := axis.location(row))})
        if places:
            entry["locations"] = places[:bounds.details]
            entry["locations_omitted"] = max(0, len(places) - bounds.details)
    if axis.seconds is not None:
        entry["seconds"] = round(sum(axis.seconds(row) for row in members), 3)
    return entry
