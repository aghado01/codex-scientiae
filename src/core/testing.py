"""Codex Scientiae test host: workspaces and evidence under ``artifacts/tests/harness``."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.test_harness.attempts import run_pytest, run_unittest
from core.test_harness.cli import main as harness_main
from core.test_harness.evidence import write_evidence
from core.test_harness.host import compile_attempts, sweep
from core.test_harness.local import CONTROLLER, _mint, _running, _update
from core.test_harness.manager import TestManager, TestPlanError, name_of
from core.test_harness.outcomes import no_duplicate_fields
from core.test_harness.run_file import Compiled, Pools, Sweep
from core.batch_engine.files import remove_tree

HARNESS_ROOT = Path("artifacts/tests/harness")
DEFAULT_CATALOG = Path("tests/catalog/suites.jsonl")
_STRIPPED_ENV = (
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "CDXSCI_REGEN_FIXTURES",
    "PYTHONPATH",
    "PYTHONHOME",
)


def pid_is_running(pid: int) -> bool | None:
    """Return whether ``pid`` is alive, or ``None`` when the OS will not report."""
    return _running(pid)


@dataclass(frozen=True)
class CodexScientiaeWorkspace:
    """One attempt's ephemeral workspace under ``artifacts/tests/harness/<attempt-id>``."""

    run_id: str
    attempt_id: str
    path: Path
    temp_dir: Path
    logs_dir: Path
    reports_dir: Path

    def child_environment(
        self, environ: Mapping[str, str] | None = None, *, coverage: bool = False,
    ) -> dict[str, str]:
        """Build child env with temp, scratch, and rate-clock paths confined under ``artifacts/``."""
        environment = dict(os.environ if environ is None else environ)
        for name in _STRIPPED_ENV:
            environment.pop(name, None)

        temp_str = str(self.temp_dir)
        json_scratch = self.temp_dir / "jsonl-scratch"
        json_scratch.mkdir(parents=True, exist_ok=True)

        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["PYTHONUTF8"] = "1"
        environment["CDXSCI_TEMP"] = temp_str
        environment["TEMP"] = temp_str
        environment["TMP"] = temp_str
        environment["TMPDIR"] = temp_str
        environment["CDXSCI_JSON_SCRATCH_ROOT"] = str(json_scratch)
        environment["CDXSCI_PROCUREMENT_RATE_CLOCK"] = str(
            self.temp_dir / "procurement-rate-clock.json"
        )
        if coverage:
            (self.path / "coverage").mkdir(exist_ok=True)
            environment["COVERAGE_FILE"] = str(self.path / "coverage" / ".coverage")
        return environment

    def record_result(self, returncode: int) -> None:
        _update(self.path, status="completed" if returncode == 0 else "failed", returncode=returncode)

    def record_interrupted(self) -> None:
        _update(self.path, status="interrupted", returncode=None)

    def cleanup(self) -> None:
        if self.path.exists():
            remove_tree(self.path)


class CodexScientiaeHost:
    """Repository host keeping all ephemeral workspaces and compiled test evidence under ``artifacts/tests/harness``."""

    dispatch_project = "core"
    trees = HARNESS_ROOT / "trees"

    def __init__(self, repository: str | os.PathLike[str], catalog: Path = DEFAULT_CATALOG) -> None:
        self.repository = Path(repository).expanduser().resolve()
        if not self.repository.is_dir():
            raise TestPlanError(f"repository does not exist: {self.repository}")
        resolved_catalog = (self.repository / catalog).resolve()
        if not resolved_catalog.is_relative_to(self.repository):
            raise TestPlanError(f"catalog is outside the repository: {catalog}")
        self.catalog = resolved_catalog

    @property
    def results(self) -> Path:
        return self._root() / "results"

    @property
    def focus(self) -> Path:
        return self._root() / "focus"

    def catalog_records(self) -> Sequence[Mapping[str, object]]:
        """Read ``.jsonl`` (one JSON object per line) or ``.json`` (object or list) catalog records."""
        try:
            text = self.catalog.read_text(encoding="utf-8")
        except OSError as error:
            raise TestPlanError(f"cannot read the test catalog {self.catalog.name}: {error}") from error

        records: list[Mapping[str, object]] = []
        try:
            if self.catalog.suffix.lower() == ".jsonl":
                for line_number, raw in enumerate(text.splitlines(), start=1):
                    stripped = raw.strip()
                    if not stripped:
                        continue
                    item = json.loads(stripped, object_pairs_hook=no_duplicate_fields)
                    if not isinstance(item, dict):
                        raise ValueError(f"line {line_number} is not a JSON object")
                    records.append(item)
            else:
                loaded = json.loads(text, object_pairs_hook=no_duplicate_fields)
                items = loaded if isinstance(loaded, list) else [loaded]
                if not all(isinstance(item, dict) for item in items):
                    raise ValueError("catalog must hold a JSON object or list of objects")
                records.extend(items)
        except ValueError as error:
            raise TestPlanError(f"cannot parse the test catalog {self.catalog.name}: {error}") from error
        return records

    def workspace(
        self, project: str, task: str, *, run_id: str | None = None,
    ) -> CodexScientiaeWorkspace:
        name_of(project, "project")
        name_of(task, "task")
        if run_id is not None and not self.is_run_id(run_id):
            raise TestPlanError(f"not a run ID: {run_id}")
        run, attempt = run_id or _mint(), _mint()
        path = self._root() / attempt
        path.mkdir()
        folders = [path / name for name in ("temp", "logs", "reports")]
        for folder in folders:
            folder.mkdir()
        record = {
            "run_id": run,
            "project": project,
            "task": task,
            "pid": os.getpid(),
            "status": "active",
            "returncode": None,
        }
        (path / CONTROLLER).write_text(json.dumps(record), encoding="utf-8")
        return CodexScientiaeWorkspace(run, attempt, path, *folders)

    def publish(
        self,
        run_id: str,
        attempt_id: str,
        payload: Mapping[str, object],
        cases_source: Path | None = None,
        output_source: Path | None = None,
    ) -> Path:
        if not (self.is_run_id(run_id) and self.is_run_id(attempt_id)):
            raise TestPlanError(f"not a run and attempt ID: {run_id}, {attempt_id}")
        return write_evidence(
            self.results / run_id / attempt_id, payload, cases_source, output_source,
        )

    def is_run_id(self, value: str) -> bool:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError, TypeError):
            return False
        return str(parsed) == value and parsed.version in (4, 7)

    def active_runs(self) -> set[str]:
        active: set[str] = set()
        for folder in self._root().iterdir():
            if not self.is_run_id(folder.name):
                continue
            try:
                state = json.loads((folder / CONTROLLER).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if state.get("status") == "active" and _running(int(state.get("pid", 0))) is not False:
                active.add(str(state.get("run_id")))
        return active

    def _root(self) -> Path:
        root = self.repository / HARNESS_ROOT
        root.mkdir(parents=True, exist_ok=True)
        return root


def manager_for(
    repository: str | os.PathLike[str], catalog: Path = DEFAULT_CATALOG,
) -> TestManager:
    """Read a repository's catalog through ``CodexScientiaeHost``."""
    return TestManager(CodexScientiaeHost(repository, catalog))


def run_tests(repository: str | os.PathLike[str], **options: Any) -> int:
    """Run pytest for this repository through ``CodexScientiaeHost``."""
    return run_pytest(CodexScientiaeHost(repository), **options)


def run_unittest_job(repository: str | os.PathLike[str], **options: Any) -> int:
    """Run unittest files on a pooled worker through ``CodexScientiaeHost``."""
    return run_unittest(CodexScientiaeHost(repository), **options)


def publish_test_evidence(
    repository: str | os.PathLike[str],
    *,
    run_id: str,
    attempt_id: str,
    payload: Mapping[str, object],
    cases_source: Path | None = None,
    output_source: Path | None = None,
) -> Path:
    """Persist ``result.json``, optional ``cases.jsonl``, and child output under ``artifacts/tests/harness/results``."""
    return CodexScientiaeHost(repository).publish(
        run_id, attempt_id, payload, cases_source=cases_source, output_source=output_source,
    )


def compile_test_run(
    repository: str | os.PathLike[str],
    *,
    run_id: str,
    attempt_ids: Sequence[str],
    pools: Pools = Pools(),
) -> Compiled:
    """Compile an invocation's job folders into its run archive."""
    return compile_attempts(CodexScientiaeHost(repository), run_id=run_id, attempt_ids=attempt_ids, pools=pools)


def sweep_test_runs(
    repository: str | os.PathLike[str], *, pools: Pools = Pools(), retain: bool = True,
) -> Sweep:
    """Compile what dead controllers left and apply retention."""
    return sweep(CodexScientiaeHost(repository), pools=pools, retain=retain)


def cli_main(argv: Sequence[str] | None = None) -> int:
    """Console entry point for ``scientiae-test``."""
    root = Path(__file__).resolve().parents[2]
    return harness_main(
        argv,
        host=CodexScientiaeHost,
        repository=root,
        catalog=DEFAULT_CATALOG,
        command="python scripts/test.py",
    )
