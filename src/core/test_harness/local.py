"""A host that needs only the standard library, for a repository that vendors the harness without writing its own.

Everything lives under ``tmp/test-harness``, which ignores itself in Git the way pytest's cache does:
``results`` holds evidence and run files, ``focus`` session targets, ``trees`` the working-tree
stamp's scratch index, and each attempt has a folder named by its ID, which records its run,
project, task, and controlling process in ``controller.json``. Tests nest their own files deep
inside an attempt, so the harness adds as few levels as it can. The catalog is a JSON file holding
one catalog record or a list of revisions. Run IDs are canonical UUIDs, version 7
where Python mints them and version 4 otherwise.
"""

from __future__ import annotations

import ctypes
import json
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..batch_engine.files import remove_tree
from .evidence import write_evidence
from .manager import TestPlanError, name_of
from .outcomes import no_duplicate_fields

ROOT = Path("tmp/test-harness")
DEFAULT_CATALOG = Path("tests/catalog.json")
CONTROLLER = "controller.json"


@dataclass(frozen=True)
class LocalWorkspace:
    """One attempt's scratch folders, with a record of the process that owns them."""

    run_id: str
    attempt_id: str
    path: Path
    temp_dir: Path
    logs_dir: Path
    reports_dir: Path

    def child_environment(self, environ: Mapping[str, str] | None = None, *, coverage: bool = False) -> dict[str, str]:
        environment = dict(os.environ if environ is None else environ)
        for name in ("TEMP", "TMP", "TMPDIR"):
            environment[name] = str(self.temp_dir)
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


class LocalHost:
    """Answer the harness for a repository with files under ``tmp/test-harness`` and a JSON catalog."""

    dispatch_project = "test-harness"
    trees = ROOT / "trees"

    def __init__(self, repository: str | os.PathLike[str], catalog: Path = DEFAULT_CATALOG) -> None:
        self.repository = Path(repository).expanduser().resolve()
        if not self.repository.is_dir():
            raise TestPlanError(f"repository does not exist: {self.repository}")
        self.catalog = (self.repository / catalog).resolve()
        if not self.catalog.is_relative_to(self.repository):
            raise TestPlanError(f"catalog is outside the repository: {catalog}")

    @property
    def results(self) -> Path:
        return self._root() / "results"

    @property
    def focus(self) -> Path:
        return self._root() / "focus"

    def catalog_records(self) -> Sequence[Mapping[str, object]]:
        try:
            loaded = json.loads(self.catalog.read_text(encoding="utf-8"), object_pairs_hook=no_duplicate_fields)
        except (OSError, ValueError) as error:
            raise TestPlanError(f"cannot read the test catalog {self.catalog.name}: {error}") from error
        records = loaded if isinstance(loaded, list) else [loaded]
        if not all(isinstance(record, dict) for record in records):
            raise TestPlanError("the test catalog must hold a catalog record or a list of them")
        return records

    def workspace(self, project: str, task: str, *, run_id: str | None = None) -> LocalWorkspace:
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
        record = {"run_id": run, "project": project, "task": task, "pid": os.getpid(), "status": "active",
                  "returncode": None}
        (path / CONTROLLER).write_text(json.dumps(record), encoding="utf-8")
        return LocalWorkspace(run, attempt, path, *folders)

    def publish(
        self, run_id: str, attempt_id: str, payload: Mapping[str, object], cases_source: Path | None = None,
        output_source: Path | None = None,
    ) -> Path:
        if not (self.is_run_id(run_id) and self.is_run_id(attempt_id)):
            raise TestPlanError(f"not a run and attempt ID: {run_id}, {attempt_id}")
        return write_evidence(self.results / run_id / attempt_id, payload, cases_source, output_source)

    def is_run_id(self, value: str) -> bool:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError, TypeError):
            return False
        return str(parsed) == value and parsed.version in (4, 7)

    def active_runs(self) -> set[str]:
        active = set()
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
        """Create the harness folder, ignoring itself in Git, before anything is written there."""
        root = self.repository / ROOT
        root.mkdir(parents=True, exist_ok=True)
        ignore = root / ".gitignore"
        if not ignore.exists():
            ignore.write_text("# Written by the test harness; everything here is disposable.\n*\n", encoding="utf-8")
        return root


def _mint() -> str:
    mint = getattr(uuid, "uuid7", uuid.uuid4)
    return str(mint())


def _update(path: Path, **changes: object) -> None:
    """Record how an attempt ended, keeping its run, project, and task."""
    record = path / CONTROLLER
    try:
        state = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    record.write_text(json.dumps({**state, **changes, "pid": os.getpid()}), encoding="utf-8")


def _running(pid: int) -> bool | None:
    """Say whether a process is alive; ``None`` when the system will not tell."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return None
        return True
    # Signal 0 is CTRL_C_EVENT on Windows, so the process is queried instead.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        error = ctypes.get_last_error()  # type: ignore[attr-defined]
        return True if error == 5 else False if error == 87 else None
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value == 259
    finally:
        kernel32.CloseHandle(handle)
