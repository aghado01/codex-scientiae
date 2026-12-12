"""Affected-suite planning, declared runtimes, and truthful dispatch results."""

import os
import json
import runpy
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from core.test_harness.changes import GitError, changed_line_numbers, changed_paths
from core.test_harness.manager import TestPlanError as PlanError
from core.testing import manager_for as Manager

ROOT = Path(__file__).resolve().parents[2]


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _manager(tmp_path, *, missing=False, suite_overrides=None):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_sample.py").write_text("def test_ok():\n    assert True\n")
    record: dict[str, Any] = {"schema_version": 1, "kind": "test.catalog", "revision": 1,
                              "environments": {"fixture": "environment"}, "global_inputs": ["policy.toml"],
                              "ignored_changes": ["issues/**"], "tiers": ["offline", "docker", "cluster", "live", "gpu"], "suites": []}
    for name in ("library", "consumer", "unrelated"):
        suite = dict(id=name, project=name, environment="fixture", paths=["tests/test_sample.py"],
                     inputs=[f"src/{name}/**"], tiers=["offline"])
        suite.update((suite_overrides or {}).get(name, {}))
        record["suites"].append(suite)
    # Planner uses a real executable file without requiring a copied interpreter to execute.
    executable = tmp_path / "environment" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    executable.parent.mkdir(parents=True)
    if not missing:
        executable.write_bytes(b"fixture")
    _append_jsonl(tmp_path / "catalog.jsonl", [record])
    return Manager(tmp_path, Path("catalog.jsonl"))


def _importing_manager(tmp_path):
    """Three suites whose tests import a library directly, through another package, or not at all."""
    files = {
        "src/library/__init__.py": "", "src/library/model.py": "VALUE = 1\n", "src/library/data.json": "{}\n",
        "src/consumer/__init__.py": "", "src/consumer/use.py": "from library.model import VALUE\n",
        "tests/test_library.py": "from library import model\n\ndef test_ok():\n    assert model.VALUE\n",
        "tests/test_consumer.py": "from consumer.use import VALUE\n\ndef test_ok():\n    assert VALUE\n",
        "tests/test_unrelated.py": "def test_ok():\n    assert True\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    executable = tmp_path / "environment" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    record = {"schema_version": 1, "kind": "test.catalog", "revision": 1, "import_roots": ["src"],
              "environments": {"fixture": "environment"}, "global_inputs": ["policy.toml"],
              "ignored_changes": ["issues/**"], "tiers": ["offline", "docker", "cluster", "live", "gpu"], "suites": [
                  {"id": name, "project": name, "environment": "fixture", "paths": [f"tests/test_{name}.py"],
                   "inputs": [f"src/{name}/**"], "tiers": ["offline"]}
                  for name in ("library", "consumer", "unrelated")]}
    _append_jsonl(tmp_path / "catalog.jsonl", [record])
    return Manager(tmp_path, Path("catalog.jsonl"))


def test_changes_select_tests_that_reach_them_then_inputs_then_everything_without_writes(tmp_path):
    manager = _importing_manager(tmp_path)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.rglob('*') if p.is_file()}

    def chosen(*changed: str, tier: str = "offline") -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
        plan = manager.plan(changed_files=list(changed), tier=tier)
        return {s.suite.id: (s.targets, s.reasons) for s in plan.selections}

    reached = chosen("src/library/model.py")
    assert reached == {
        "consumer": (("tests/test_consumer.py",), ("reaches src/library/model.py: tests/test_consumer.py > "
                                                    "src/consumer/use.py > src/library/model.py",)),
        "library": (("tests/test_library.py",), ("reaches src/library/model.py: tests/test_library.py > "
                                                  "src/library/model.py",)),
    }
    assert [job.paths for job in manager.plan(changed_files=["src/library/model.py"]).selections[0].jobs] == [
        ("tests/test_consumer.py",)]
    assert chosen("src/library/data.json") == {"library": ((), ("changed: src/library/data.json",))}
    assert chosen("tests/test_unrelated.py") == {
        "unrelated": (("tests/test_unrelated.py",), ("changed: tests/test_unrelated.py",))}
    assert chosen("src/library/model.py", "src/library/data.json")["library"][0] == ()
    assert set(chosen("unmapped.file")) == set(chosen("policy.toml")) == {"library", "consumer", "unrelated"}
    assert chosen("policy.toml")["unrelated"] == ((), ("shared policy: policy.toml",))
    assert chosen("issues/private.md") == {} and chosen("src/library/model.py", tier="live") == {}
    assert manager.plan(changed_files=["issues/private.md"]).ignored == ("issues/private.md",)
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.rglob('*') if p.is_file()}
    assert len(manager.plan(suites=["library"]).selections) == 1


def test_plan_reports_missing_interpreter_and_refuses_unknown_suite(tmp_path):
    manager = _manager(tmp_path, missing=True)
    plan = manager.plan(suites=["library"])
    assert plan.selections[0].unavailable
    code, report = manager.run(plan, runner=lambda *a, **kw: pytest.fail("unavailable suite ran"))
    assert code == 3 and report["results"][0]["status"] == "unavailable"
    assert not list(tmp_path.glob("tmp/core/test-dispatch/*"))
    with pytest.raises(PlanError, match="unknown suite"):
        manager.plan(suites=["typo"])
    with pytest.raises(PlanError, match="does not declare"):
        manager.plan(suites=["library"], tier="live")


@pytest.mark.parametrize("selection,active", [
    ({"all_suites": True}, ["consumer", "unrelated"]),
    ({"changed_files": ["unmapped.file"]}, ["consumer", "unrelated"]),
    ({"suites": ["library"]}, []),
])
def test_deferred_suites_remain_visible_without_launching_or_blocking_others(tmp_path, selection, active):
    reason = "Project deferred until its workload is resumed."
    manager = _manager(tmp_path, missing=not active, suite_overrides={
        "library": {"deferred_reason": reason, "paths": ["tests/not_provisioned.py"]},
    })
    plan = manager.plan(**selection)
    [deferred] = [s for s in plan.selections if s.suite.id == "library"]
    assert deferred.suite.deferred_reason == reason and not deferred.unavailable
    seen = []
    def run(repository, **kwargs):
        seen.append(kwargs["project"])
        kwargs["result_observer"]({"tests": 1, "skipped": 0, "errors": 0, "failures": 0})
        return 0
    code, report = manager.run(plan, runner=run, fail_fast=True)
    assert code == 0 and seen == active
    assert report["status"] == ("passed_with_deferrals" if active else "not_exercised")
    assert {"suite": "library", "status": "deferred", "reason": reason} in report["results"]


@pytest.mark.parametrize("reason", [None, "", "  ", False])
def test_catalog_deferral_requires_an_explicit_reason(tmp_path, reason):
    with pytest.raises(PlanError, match="deferred_reason must be a nonempty string"):
        _manager(tmp_path, suite_overrides={"library": {"deferred_reason": reason}})


def test_reactivation_restores_prerequisite_checks(tmp_path):
    manager = _manager(tmp_path, missing=True, suite_overrides={
        "library": {"deferred_reason": "Workload deferred.", "paths": ["tests/not_provisioned.py"]},
    })
    record = _read_jsonl(manager.catalog)[-1]
    record["revision"] += 1
    next(s for s in record["suites"] if s["id"] == "library").pop("deferred_reason")
    _append_jsonl(manager.catalog, [record])
    manager = Manager(tmp_path, manager.catalog)
    plan = manager.plan(suites=["library"])
    assert len(plan.selections[0].unavailable) == 2
    code, report = manager.run(plan, runner=lambda *a, **kw: pytest.fail("unavailable suite ran"))
    assert code == 3 and report["status"] == "incomplete"
    assert report["results"][0]["status"] == "unavailable"


@pytest.mark.parametrize("outcome,expected_code", [("failed", 1), ("partial", 3), ("unavailable", 3)])
def test_deferral_does_not_hide_active_failures_or_incomplete_checks(tmp_path, outcome, expected_code):
    manager = _manager(tmp_path, missing=outcome == "unavailable", suite_overrides={
        "library": {"deferred_reason": "Workload deferred."},
    })
    def run(repository, **kwargs):
        assert outcome != "unavailable"
        kwargs["result_observer"]({"tests": 2, "skipped": int(outcome == "partial"),
                                   "errors": 0, "failures": int(outcome == "failed")})
        return int(outcome == "failed")
    code, report = manager.run(manager.plan(all_suites=True), runner=run, fail_fast=True)
    assert code == expected_code
    assert report["status"] == ("failed" if expected_code == 1 else "incomplete")
    assert [r["status"] for r in report["results"]] == [outcome, "deferred", "not_run"]


def test_dispatch_uses_declared_interpreter_and_same_run_distinct_suite_attempts(tmp_path):
    manager = _manager(tmp_path)
    seen = []
    def run(repository, **kwargs):
        seen.append(kwargs)
        kwargs["result_observer"]({"tests": 2, "skipped": 0, "errors": 0, "failures": 0})
        return 0
    code, report = manager.run(manager.plan(suites=["library", "consumer"]), runner=run, keep_workdir=True)
    assert code == 0 and len(seen) == 2
    assert {r["run_id"] for r in seen} == {report["run_id"]}
    assert all(r["interpreter"].startswith(str(tmp_path)) for r in seen)
    assert all("not live" in r["arguments"][-1] for r in seen)
    assert list(tmp_path.glob("artifacts/tests/harness/*/reports/test-dispatch.json"))


@pytest.mark.parametrize("counts,status", [
    ({"tests": 1, "skipped": 1, "errors": 0, "failures": 0}, "unverified"),
    ({"tests": 2, "skipped": 1, "errors": 0, "failures": 0}, "partial"),
])
def test_skip_and_fail_fast_are_not_passes(tmp_path, counts, status):
    manager = _manager(tmp_path)
    def run(repository, **kwargs):
        kwargs["result_observer"](counts)
        return 0
    code, report = manager.run(manager.plan(all_suites=True), runner=run, fail_fast=True)
    assert code == 3
    assert [r["status"] for r in report["results"]] == [status, "not_run", "not_run"]


@pytest.mark.parametrize("deferred", [False, True])
def test_interruption_retains_current_and_unstarted_outcomes(tmp_path, deferred):
    overrides = {"library": {"deferred_reason": "Workload deferred."}} if deferred else None
    manager = _manager(tmp_path, suite_overrides=overrides)
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        manager.run(manager.plan(all_suites=True), runner=interrupt, keep_workdir=True)
    [path] = list(tmp_path.glob("artifacts/tests/harness/*/reports/test-dispatch.json"))
    report = json.loads(path.read_text())
    assert report["status"] == "interrupted"
    assert [r["status"] for r in report["results"]] == [
        "interrupted", "deferred" if deferred else "not_run", "not_run",
    ]


def test_audit_reads_files_git_would_track_and_exits_one_on_a_high_finding(tmp_path, capsys):
    manager = _importing_manager(tmp_path)
    subprocess.run(["git", "-C", str(tmp_path), "init", "--quiet"], check=True)
    for name, text in {"tests/extra/test_orphan.py": "", "hidden/test_hidden.py": "", ".gitignore": "hidden/\n"}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert [(f.kind, f.path) for f in manager.audit() if f.confidence == "high"] == [
        ("orphan_test", "tests/extra/test_orphan.py")]
    main = runpy.run_path(str(ROOT / "scripts/test.py"))["main"]
    arguments = ["--repository", str(tmp_path), "--catalog", "catalog.jsonl", "--audit"]
    assert main(arguments) == 1
    assert "orphan_test tests/extra/test_orphan.py: no suite holds it" in capsys.readouterr().out
    assert main([*arguments, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)[0]["kind"] == "orphan_test"
    with pytest.raises(SystemExit):
        main([*arguments, "--all"])


def test_changed_lines_are_added_or_modified_lines_of_python_files_and_untracked_files_whole(tmp_path):
    def git(*args):
        result = subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
    git("init", "--quiet")
    (tmp_path / "a.py").write_text("one\ntwo\nthree\nfour\n")
    (tmp_path / "gone.py").write_text("x\n")
    (tmp_path / "notes.txt").write_text("before\n")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--quiet", "-m", "fixture")
    (tmp_path / "a.py").write_text("one\nTWO\nthree\nfour\nfive\n")
    (tmp_path / "gone.py").unlink()
    (tmp_path / "notes.txt").write_text("after\n")
    (tmp_path / "new.py").write_text("a\nb\nc\n")
    assert changed_line_numbers(tmp_path) == {"a.py": [2, 5], "new.py": [1, 2, 3]}
    with pytest.raises(GitError):
        changed_line_numbers(tmp_path, since="no-such-ref")
    main = runpy.run_path(str(ROOT / "scripts/test.py"))["main"]
    with pytest.raises(SystemExit):
        main(["--repository", str(tmp_path), "--check-lines", "--all"])


def test_git_selection_includes_staged_unstaged_untracked_and_deleted_paths(tmp_path):
    def git(*args):
        result = subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
    git("init", "--quiet")
    for name in ("staged", "unstaged", "deleted"):
        (tmp_path / name).write_text("before")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--quiet", "-m", "fixture")
    (tmp_path / "staged").write_text("after")
    git("add", "staged")
    (tmp_path / "unstaged").write_text("after")
    (tmp_path / "deleted").unlink()
    (tmp_path / "new file").write_text("new")
    assert changed_paths(tmp_path) == ["deleted", "new file", "staged", "unstaged"]
    assert changed_paths(tmp_path, since="HEAD") == changed_paths(tmp_path)


def test_since_compares_from_the_merge_base_so_later_base_commits_are_not_this_branchs_changes(tmp_path):
    def git(*args):
        result = subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Fixture",
                                 "-c", "user.email=fixture@example.invalid", *args], capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
    def commit(name):
        (tmp_path / name).write_text(name)
        git("add", name)
        git("commit", "--quiet", "-m", name)
    git("init", "--quiet", "--initial-branch=base")
    commit("shared")
    git("checkout", "--quiet", "-b", "work")
    commit("mine")
    git("checkout", "--quiet", "base")
    commit("theirs")
    git("checkout", "--quiet", "work")
    (tmp_path / "uncommitted").write_text("uncommitted")
    assert changed_paths(tmp_path, since="base") == ["mine", "uncommitted"]


def test_repository_catalog_covers_every_core_test_once():
    manager = Manager(ROOT, Path("tests/catalog/suites.jsonl"))
    core_paths = [p for suite in manager.suites.values() for p in suite.paths if p.startswith("tests/core/")]
    actual = {p.relative_to(ROOT).as_posix() for p in (ROOT / "tests/core").glob("test_*.py")}
    assert set(core_paths) == actual
    assert len(core_paths) == len(set(core_paths))


def test_real_cli_dispatch_reads_catalog_and_counts_tests():
    # A bounded real slice avoids recursively selecting the manager's own tests.
    base = [
        sys.executable, str(ROOT / "scripts/test.py"),
        "--suite", "jsonl-engine", "-k", "test_iteration_list_and_len_all_agree",
    ]
    target = ["tests/jsonl_engine/test_reader.py"]
    result = subprocess.run([*base, *target], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "passed: 1 test in 1 suite" in result.stdout
    assert "1 passed, 0 failed, 0 errors, 0 skipped" in result.stdout
    assert "--rollup --run-id " in result.stdout
    assert '"returncode":' not in result.stdout
    full = subprocess.run([*base, "--json", *target], cwd=ROOT, capture_output=True, text=True, check=False)
    assert full.returncode == 0, full.stdout + full.stderr
    assert '"suite": "jsonl-engine"' in full.stdout
    assert '"returncode":' in full.stdout
    assert '"tests": 1' in full.stdout


def test_dispatch_preserves_codex_pytest_policy_without_plugin_autoload(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    policy = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(policy, encoding="utf-8")
    (tmp_path / "tests/test_sample.py").write_text(
        "import os, sys\n"
        "def test_selected(pytestconfig):\n"
        "    assert not pytestconfig.pluginmanager.hasplugin('cacheprovider')\n"
        "    assert sys.dont_write_bytecode\n"
        "    assert os.environ.get('CDXSCI_TEMP')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    plan = manager.plan(suites=["library"])
    plan = replace(plan, selections=(replace(plan.selections[0], interpreter=sys.executable),))
    code, report = manager.run(plan)
    assert code == 0
    assert report["results"][0]["counts"] == {
        "tests": 1, "skipped": 0, "errors": 0, "failures": 0,
    }
