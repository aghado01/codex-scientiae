"""What a repository supplies to run its tests, and the evidence steps that need only that.

The harness decides nothing about where a repository keeps scratch space or evidence, how it stores
its catalog, or how it names runs. A host answers those questions, and the harness asks only
through this interface. A run's own promises, such as keeping paths inside the repository, stay
with the harness.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from .run_file import Compiled, Pools, Sweep, append_ledger, compile_run, remove_bundles, sweep_runs


class Workspace(Protocol):
    """Scratch space for one attempt: the host creates it, the harness fills and cleans it."""

    @property
    def run_id(self) -> str: ...

    @property
    def attempt_id(self) -> str: ...

    @property
    def path(self) -> Path: ...

    @property
    def temp_dir(self) -> Path: ...

    @property
    def logs_dir(self) -> Path: ...

    @property
    def reports_dir(self) -> Path: ...

    def child_environment(self, environ: Mapping[str, str] | None = None, *, coverage: bool = False) -> dict[str, str]:
        """Return the environment a test process gets, with temporary files redirected into the workspace."""
        ...

    def record_result(self, returncode: int) -> None: ...

    def record_interrupted(self) -> None: ...

    def cleanup(self) -> None: ...


class Host(Protocol):
    """A repository's answers to where things live and how runs are named.

    ``results`` and ``focus`` are absolute folders. ``trees`` is a repository-relative scratch
    folder for the working-tree stamp, which Git needs relative. ``dispatch_project`` names the
    workspace a dispatch controller records itself in.
    """

    @property
    def repository(self) -> Path: ...

    @property
    def catalog(self) -> Path: ...

    @property
    def results(self) -> Path: ...

    @property
    def focus(self) -> Path: ...

    @property
    def trees(self) -> Path: ...

    @property
    def dispatch_project(self) -> str: ...

    def catalog_records(self) -> Sequence[Mapping[str, object]]:
        """Return every catalog record; the harness picks the newest revision and checks it."""
        ...

    def workspace(self, project: str, task: str, *, run_id: str | None = None) -> Workspace:
        """Allocate a fresh attempt workspace, minting a run ID unless one is given."""
        ...

    def publish(
        self, run_id: str, attempt_id: str, payload: Mapping[str, object], cases_source: Path | None = None,
        output_source: Path | None = None,
    ) -> Path:
        """Write one job's evidence folder under ``results`` and return its ``result.json``."""
        ...

    def is_run_id(self, value: str) -> bool:
        """Say whether a string is a run or attempt ID this host would have made."""
        ...

    def active_runs(self) -> set[str]:
        """Return runs whose controller is still alive, which retention and salvage leave alone."""
        ...


def compile_attempts(host: Host, *, run_id: str, attempt_ids: Sequence[str], pools: Pools = Pools()) -> Compiled:
    """Compile an invocation's job folders into ``<run>.<attempt>.zip`` and remove them.

    A failure keeps the folders for the next sweep and reaches the caller as a runner fault. The
    ledger only adds history, so failing to write it does not.
    """
    for value in (run_id, *attempt_ids):
        if not host.is_run_id(value):
            raise ValueError(f"not a run or attempt ID: {value}")
    bundles = [host.results / run_id / attempt for attempt in attempt_ids]
    compiled = compile_run(host.results / f"{run_id}.{attempt_ids[-1]}.zip", bundles, detail=pools.detail)
    remove_bundles([bundle for bundle in bundles if bundle.exists()])
    try:
        append_ledger(host.results, compiled)
    except OSError:
        pass
    return compiled


def sweep(host: Host, *, pools: Pools = Pools(), retain: bool = True) -> Sweep:
    """Compile what dead controllers left and, with ``retain``, apply retention."""
    return sweep_runs(host.results, pools=pools, is_run_id=host.is_run_id, active_runs=host.active_runs(),
                      retain=retain)
