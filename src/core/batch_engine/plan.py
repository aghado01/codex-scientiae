"""Jobs and the plans that validate them before any work starts."""

from __future__ import annotations

import math
import os
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path


class PlanError(ValueError):
    """A plan is invalid; ``errors`` names every problem found."""

    def __init__(self, errors: Sequence[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = tuple(errors)


@dataclass(frozen=True)
class Job:
    """One unit of work, run by ``work`` on a worker thread.

    ``estimated_cost`` is a hint: higher starts first, and it never changes a job's identity.
    ``writes`` declares output paths, which must not collide across jobs. Jobs sharing a name in
    ``locks`` never overlap. An ``exclusive`` job runs alone, after the shared queue.
    """

    id: str
    work: Callable[[JobContext], object]
    estimated_cost: float = 1.0
    writes: tuple[Path, ...] = ()
    locks: tuple[str, ...] = ()
    exclusive: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class JobContext:
    """What a running job receives. Long work honors ``cancel``."""

    job: Job
    cancel: threading.Event


@dataclass(frozen=True)
class Plan:
    """Validated jobs in caller order, and the order they are offered to workers."""

    jobs: tuple[Job, ...]
    dispatch_order: tuple[int, ...]


def build_plan(jobs: Iterable[Job]) -> Plan:
    """Validate every job before work starts, raising ``PlanError`` with all the problems found."""
    listed = tuple(jobs)
    errors: list[str] = []
    seen: set[str] = set()
    for job in listed:
        if not job.id.strip():
            errors.append("job IDs must not be blank")
        if job.id.casefold() in seen:
            errors.append(f"duplicate job ID: {job.id}")
        seen.add(job.id.casefold())
        if isinstance(job.estimated_cost, bool) or not math.isfinite(job.estimated_cost) or job.estimated_cost < 0:
            errors.append(f"estimated cost must be finite and not negative: {job.id}")
        if any(not lock.strip() for lock in job.locks):
            errors.append(f"lock names must not be blank: {job.id}")
    errors.extend(_write_collisions(listed))
    if errors:
        raise PlanError(errors)
    order = sorted(range(len(listed)), key=lambda index: (listed[index].exclusive, -listed[index].estimated_cost, index))
    return Plan(listed, tuple(order))


def _write_collisions(jobs: Sequence[Job]) -> list[str]:
    """Name jobs whose declared writes are equal or nested."""
    owners: dict[str, list[str]] = {}
    for job in jobs:
        for declared in job.writes:
            owners.setdefault(_normalized(declared), []).append(job.id)
    errors: list[str] = []
    for path, names in owners.items():
        if len(set(names)) > 1:
            errors.append(f"jobs write the same path {path}: {', '.join(sorted(set(names)))}")
        for parent in map(str, Path(path).parents):
            for other in owners.get(parent, ()):
                if other not in names:
                    errors.append(f"{names[0]} writes {path} inside {parent}, written by {other}")
    return errors


def _normalized(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))
