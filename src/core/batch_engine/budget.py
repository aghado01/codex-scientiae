"""How many workers a batch may use."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Budget:
    """The resolved worker count, how it was chosen, and the inputs behind it."""

    workers: int
    policy: str
    warnings: tuple[str, ...]
    logical_cores: int
    reserved_cores: int
    item_count: int


def resolve_budget(
    item_count: int, *, max_workers: int | None = None, preferred_workers: int | None = None,
    reserved_cores: int = 2, min_items_per_worker: int = 1, logical_cores: int | None = None,
) -> Budget:
    """Resolve workers from an explicit limit, a project's preference, or the machine.

    ``max_workers`` is honored above the core count, with a warning, because subprocess and I/O
    jobs can use more workers than cores. ``preferred_workers`` is capped by logical cores minus
    ``reserved_cores``, which is also the default. No batch uses more workers than it has items.
    """
    if item_count < 0 or reserved_cores < 0 or min_items_per_worker < 1:
        raise ValueError("item count, reserved cores, and items per worker are out of range")
    for name, value in (("max_workers", max_workers), ("preferred_workers", preferred_workers)):
        if value is not None and value < 1:
            raise ValueError(f"{name} must be at least 1")
    logical = max(1, os.cpu_count() or 1) if logical_cores is None else max(1, logical_cores)
    available = max(1, logical - min(reserved_cores, logical - 1))
    warnings: tuple[str, ...] = ()
    if max_workers is not None:
        policy, ceiling = "explicit", max_workers
        if max_workers > logical:
            warnings = (f"max_workers ({max_workers}) exceeds logical cores ({logical}); kept for subprocess or I/O work",)
    elif preferred_workers is not None:
        policy, ceiling = "preferred", min(preferred_workers, available)
    else:
        policy, ceiling = "auto", available
    graded = max(1, math.ceil(item_count / min_items_per_worker))
    return Budget(min(item_count, ceiling, graded), policy, warnings, logical, reserved_cores, item_count)
