"""CodexScientiaeHost confinement, environment boundary, catalog loading, and evidence compilation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from core.test_harness.manager import TestPlanError as PlanError
from core.test_harness.run_file import RunFile, find_run
from core.testing import (
    DEFAULT_CATALOG,
    HARNESS_ROOT,
    CodexScientiaeHost,
    compile_test_run,
    manager_for,
    run_tests,
)

ROOT = Path(__file__).resolve().parents[2]


def test_workspace_confines_paths_and_env_under_artifacts(tmp_path: Path) -> None:
    host = CodexScientiaeHost(tmp_path)
    ws = host.workspace("core", "pytest")
    try:
        artifacts_root = (tmp_path / "artifacts").resolve()
        assert ws.path.resolve().is_relative_to(artifacts_root)
        assert ws.temp_dir.resolve().is_relative_to(artifacts_root)
        assert host.results.resolve().is_relative_to(artifacts_root)
        assert host.focus.resolve().is_relative_to(artifacts_root)
        assert host.trees == HARNESS_ROOT / "trees"
        assert ws.run_id in host.active_runs()

        env = ws.child_environment(
            {
                "PATH": "keep",
                "PYTEST_ADDOPTS": "--bad",
                "PYTHONPATH": "/bad",
                "PYTHONHOME": "/bad",
                "CDXSCI_REGEN_FIXTURES": "1",
            }
        )
        assert env["PATH"] == "keep"
        assert "PYTEST_ADDOPTS" not in env
        assert "PYTHONPATH" not in env
        assert "PYTHONHOME" not in env
        assert "CDXSCI_REGEN_FIXTURES" not in env
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert env["PYTHONUTF8"] == "1"
        assert Path(env["CDXSCI_TEMP"]).resolve() == ws.temp_dir.resolve()
        assert env["TEMP"] == env["CDXSCI_TEMP"]
        assert env["TMP"] == env["CDXSCI_TEMP"]
        assert env["TMPDIR"] == env["CDXSCI_TEMP"]
        assert Path(env["CDXSCI_JSON_SCRATCH_ROOT"]).is_dir()
        assert Path(env["CDXSCI_JSON_SCRATCH_ROOT"]).resolve().is_relative_to(artifacts_root)
        assert Path(env["CDXSCI_PROCUREMENT_RATE_CLOCK"]).resolve().is_relative_to(artifacts_root)

        ws.record_result(0)
        assert ws.run_id not in host.active_runs()
    finally:
        ws.cleanup()
    assert not ws.path.exists()


def test_host_reads_jsonl_and_json_catalogs_and_rejects_escape(tmp_path: Path) -> None:
    jsonl = tmp_path / "catalog.jsonl"
    jsonl.write_text(
        json.dumps({"revision": 1, "suites": []}) + "\n\n" + json.dumps({"revision": 2, "suites": []}) + "\n",
        encoding="utf-8",
    )
    assert [r["revision"] for r in CodexScientiaeHost(tmp_path, Path("catalog.jsonl")).catalog_records()] == [1, 2]

    plain_json = tmp_path / "catalog.json"
    plain_json.write_text(json.dumps({"revision": 3, "suites": []}), encoding="utf-8")
    assert [r["revision"] for r in CodexScientiaeHost(tmp_path, Path("catalog.json")).catalog_records()] == [3]

    with pytest.raises(PlanError, match="outside the repository"):
        CodexScientiaeHost(tmp_path, Path("../escape.jsonl"))


def test_run_tests_satisfies_conftest_boundary_and_compiles_evidence(tmp_path: Path) -> None:
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text(
        (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_boundary.py").write_text(
        "import os, sys, tempfile\n"
        "from pathlib import Path\n"
        "def test_temp_is_inside_artifacts(tmp_path):\n"
        "    artifacts = (Path(__file__).resolve().parents[1] / 'artifacts').resolve()\n"
        "    assert sys.dont_write_bytecode\n"
        "    assert tmp_path.resolve().is_relative_to(artifacts)\n"
        "    assert Path(os.environ['CDXSCI_TEMP']).resolve().is_relative_to(artifacts)\n"
        "    assert Path(tempfile.gettempdir()).resolve().is_relative_to(artifacts)\n",
        encoding="utf-8",
    )

    counts: dict[str, int] = {}
    observed: dict[str, object] = {}
    code = run_tests(
        tmp_path,
        project="core",
        arguments=["tests/test_boundary.py"],
        interpreter=sys.executable,
        result_observer=counts.update,
        execution_observer=observed.update,
    )
    assert code == 0
    assert counts == {"tests": 1, "failures": 0, "errors": 0, "skipped": 0}
    report_path = Path(str(observed["report_path"]))
    run_id = report_path.parent.parent.name
    attempt_id = str(observed["attempt_id"])
    compiled = compile_test_run(tmp_path, run_id=run_id, attempt_ids=[attempt_id])
    assert compiled.path.is_file()
    found = find_run(CodexScientiaeHost(tmp_path).results, run_id=run_id)
    assert found == compiled.path
    summary = RunFile(found).summary()
    assert summary["status"] == "passed"


def test_repository_catalog_loads_and_covers_all_python_tests() -> None:
    manager = manager_for(ROOT, DEFAULT_CATALOG)
    findings = [f for f in manager.audit() if f.confidence == "high"]
    assert findings == [], f"Unexpected high-confidence catalog audit findings: {findings}"
