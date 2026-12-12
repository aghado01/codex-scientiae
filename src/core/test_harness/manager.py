"""Declared test suites, change-based selection, and interpreter dispatch."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from ..batch_engine.budget import resolve_budget
from ..batch_engine.executor import valid_limit
from ..batch_engine.pool import WorkerPool
from ..batch_engine.rollups import RollupError
from .attempts import run_pytest, run_unittest
from .audit import AuditSuite, Finding, audit as audit_catalog
from .case_rollups import batch_rollups
from .changes import repository_files, working_tree_id
from .dispatch import PlannedSuite, SuiteDispatch, SuiteJob
from .escapes import REPORT_LIMIT, find_escapes, record_escapes
from .evidence import repository_relative
from .host import Host, Workspace
from .impact import ImportGraph
from .lines import summarize_lines
from .outcomes import aggregate_status
from .rerun import Rerun
from .run_file import DETAIL_LEVELS, RUNNING, Pools

DEFAULT_TIERS = ("offline",)
CONCURRENCY = ("exclusive", "shared")
SPLITS = ("suite", "file")
DRIVERS = ("pytest", "unittest")
FAULT_EXIT = 4
_CATALOG_FIELDS = frozenset({
    "schema_version", "kind", "revision", "environments", "global_inputs", "ignored_changes", "default_timeout_seconds",
    "default_workers", "reserved_cores", "default_concurrency", "suites", "batches", "retention", "import_roots",
    "tiers",
})
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_SUITE_FIELDS = frozenset({
    "id", "project", "environment", "paths", "inputs", "tiers", "timeout_seconds", "deferred_reason",
    "concurrency", "locks", "split", "driver", "jobs_per_worker",
})


class TestPlanError(ValueError):
    """A test catalog or requested dispatch is invalid."""


@dataclass(frozen=True)
class Suite:
    id: str
    project: str
    environment: str
    paths: tuple[str, ...]
    inputs: tuple[str, ...]
    tiers: tuple[str, ...]
    deferred_reason: str | None = None
    timeout_seconds: float | None = None
    concurrency: str = "exclusive"
    locks: tuple[str, ...] = ()
    split: str = "suite"
    driver: str = "pytest"
    jobs_per_worker: int | None = None


@dataclass(frozen=True)
class JobSpec:
    """One pytest invocation a suite runs as, with its size as a scheduling hint."""

    id: str
    paths: tuple[str, ...]
    estimated_cost: float


@dataclass(frozen=True)
class Selection:
    suite: Suite
    interpreter: str
    reasons: tuple[str, ...]
    unavailable: tuple[str, ...]
    jobs: tuple[JobSpec, ...] = ()
    targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class Batch:
    """A named selection: whole suites, narrowed targets, and how to run them."""

    name: str
    suites: tuple[str, ...]
    targets: tuple[str, ...]
    description: str = ""
    workers: int | None = None
    fail_fast: bool = False
    tier: str | None = None


@dataclass(frozen=True)
class TestPlan:
    repository: str
    catalog: str
    revision: int
    tier: str
    selections: tuple[Selection, ...]
    ignored: tuple[str, ...]
    keyword: str | None = None
    fail_fast: bool = False
    timeout_seconds: float | None = None
    selection: str | None = None
    workers: int | None = None
    previous_failures: tuple[str, ...] = ()
    changes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_evidence(self) -> dict[str, Any]:
        """Return the plan with repository-relative paths for retained evidence."""
        record = self.to_dict()
        record["repository"] = "."
        record["catalog"] = repository_relative(self.catalog, self.repository)
        for selection in record["selections"]:
            selection["interpreter"] = repository_relative(selection["interpreter"], self.repository)
        return record


class TestManager:
    """Read a committed catalog and dispatch its suites in their declared environments."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self.repository = host.repository
        self.catalog = host.catalog
        records = host.catalog_records()
        revisions: dict[int, Mapping[str, object]] = {}
        for rec in records:
            if rec.get("schema_version") != 1 or rec.get("kind") != "test.catalog":
                raise TestPlanError("unsupported test catalog record")
            revision = rec.get("revision")
            if type(revision) is not int or revision < 1 or revision in revisions:
                raise TestPlanError("catalog revisions must be unique positive integers")
            revisions[revision] = rec
        if not revisions:
            raise TestPlanError("test catalog is empty")
        self.revision = max(revisions)
        active_record = revisions[self.revision]
        _known_fields(active_record, _CATALOG_FIELDS, "catalog")
        self.tiers = _tier_names(active_record.get("tiers", list(DEFAULT_TIERS)))
        self.ignored = _strings(active_record.get("ignored_changes"), "ignored_changes", allow_empty=True)
        self.global_inputs = _strings(active_record.get("global_inputs"), "global_inputs")
        raw_timeout = active_record.get("default_timeout_seconds")
        if "default_timeout_seconds" in active_record and not valid_limit(raw_timeout):
            raise TestPlanError("default_timeout_seconds must be a positive finite number")
        default_timeout = raw_timeout if isinstance(raw_timeout, (int, float)) else None
        self.default_workers = _whole_number(active_record, "default_workers", 1, minimum=1)
        self.reserved_cores = _whole_number(active_record, "reserved_cores", 2, minimum=0)
        default_concurrency = active_record.get("default_concurrency", "exclusive")
        if default_concurrency not in CONCURRENCY:
            raise TestPlanError("default_concurrency must be exclusive or shared")
        environments = active_record.get("environments")
        if not isinstance(environments, dict) or not environments:
            raise TestPlanError("catalog environments are required")
        self.environments: dict[str, str] = {}
        for name, directory in environments.items():
            name_of(name, "environment")
            if not isinstance(directory, str):
                raise TestPlanError("environment directory must be a string")
            _relative(directory)
            self.environments[name] = directory
        raw_suites = active_record.get("suites")
        if not isinstance(raw_suites, list) or not raw_suites:
            raise TestPlanError("catalog suites are required")
        self.suites: dict[str, Suite] = {}
        for raw in raw_suites:
            if not isinstance(raw, dict):
                raise TestPlanError("suite must be an object")
            name = name_of(raw.get("id"), "suite")
            _known_fields(raw, _SUITE_FIELDS, f"suite {name}")
            project = name_of(raw.get("project"), "project")
            if name in self.suites or raw.get("environment") not in self.environments:
                raise TestPlanError(f"duplicate suite or unknown environment: {name}")
            paths = _strings(raw.get("paths"), "paths")
            inputs = _strings(raw.get("inputs"), "inputs")
            for path in (*paths, *inputs):
                _relative(path)
            tiers = _strings(raw.get("tiers"), "tiers")
            if set(tiers) - set(self.tiers):
                raise TestPlanError(f"unsupported test tiers: {name}")
            deferred_reason = raw.get("deferred_reason")
            if "deferred_reason" in raw and (not isinstance(deferred_reason, str) or not deferred_reason.strip()):
                raise TestPlanError(f"deferred_reason must be a nonempty string: {name}")
            timeout = raw.get("timeout_seconds", default_timeout)
            if "timeout_seconds" in raw and not valid_limit(timeout):
                raise TestPlanError(f"timeout_seconds must be a positive finite number: {name}")
            concurrency = raw.get("concurrency", default_concurrency)
            split = raw.get("split", "suite")
            if concurrency not in CONCURRENCY or split not in SPLITS:
                raise TestPlanError(f"unsupported concurrency or split: {name}")
            driver = raw.get("driver", "pytest")
            if driver not in DRIVERS:
                raise TestPlanError(f"unsupported driver: {name}")
            if driver != "pytest" and set(tiers) != {"offline"}:
                raise TestPlanError(f"only pytest suites have tiers beyond offline: {name}")
            jobs_per_worker = (_whole_number(raw, "jobs_per_worker", 1, minimum=1) if "jobs_per_worker" in raw else None)
            self.suites[name] = Suite(name, project, raw["environment"], paths, inputs, tiers,
                                      deferred_reason, timeout, concurrency,
                                      _strings(raw.get("locks", []), "locks", allow_empty=True), split,
                                      driver, jobs_per_worker)
        self.import_roots = tuple(_relative(root) for root in
                                  _strings(active_record.get("import_roots", []), "import_roots", allow_empty=True))
        self.batches = _batches(active_record.get("batches", {}), self.suites, self.tiers)
        self.pools = _pools(active_record.get("retention", {}))

    def plan(
        self, *, suites: Sequence[str] = (), changed_files: Sequence[str] | None = None,
        all_suites: bool = False, tier: str = "offline", keyword: str | None = None,
        fail_fast: bool = False, timeout_seconds: float | None = None, targets: Sequence[str] = (),
        targets_within_suites: bool = False, selection: str | None = None,
    ) -> TestPlan:
        """Select explicit suites, test targets, or what changed files can affect.

        A target is a test file or test ID. It narrows the suite that owns it, which keeps that
        suite's environment and deadline, and other named suites run whole. ``targets_within_suites``
        requires each target to belong to a named suite. For changes, see ``_select_changes``.
        """
        if tier not in self.tiers:
            raise TestPlanError(f"unknown test tier {tier}; the catalog names {', '.join(self.tiers)}")
        if timeout_seconds is not None and not valid_limit(timeout_seconds):
            raise TestPlanError("timeout must be a positive finite number of seconds")
        if sum((bool(suites) or bool(targets), changed_files is not None, all_suites)) != 1:
            raise TestPlanError("select suites, test targets, changed files, or all suites")
        reasons: dict[str, set[str]] = {}
        ignored: list[str] = []
        narrowed: dict[str, list[str]] = {}

        def select(name: str, reason: str) -> None:
            if name not in self.suites:
                raise TestPlanError(f"unknown suite: {name}")
            reasons.setdefault(name, set()).add(reason)

        if suites or targets or all_suites:
            for name in self.suites if all_suites else suites:
                select(name, "explicit selection")
            for raw in targets:
                target = _target(raw)
                owner = self._owner(target.split("::", 1)[0], suites if targets_within_suites else ())
                select(owner.id, "explicit target")
                narrowed.setdefault(owner.id, []).append(target)
        else:
            ignored, by_change = self._select_changes(changed_files or ())
            for name, (why, files) in by_change.items():
                for reason in why:
                    select(name, reason)
                if files:
                    narrowed[name] = list(files)
        selected: list[Selection] = []
        for name in sorted(reasons):
            suite = self.suites[name]
            if tier not in suite.tiers:
                if suites or (name in narrowed and changed_files is None):
                    raise TestPlanError(f"suite {name} does not declare tier {tier}")
                continue
            environment = _contained(self.repository, Path(self.environments[suite.environment]))
            executable = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            unavailable = []
            if suite.deferred_reason is None:
                if not executable.is_file():
                    unavailable.append(f"interpreter unavailable: {repository_relative(executable, self.repository)}")
                for path in suite.paths:
                    if not _contained(self.repository, Path(path)).exists():
                        unavailable.append(f"suite path unavailable: {path}")
            suite_targets = tuple(dict.fromkeys(narrowed.get(name, ())))
            jobs = (self._job_specs(suite, suite_targets) if suite.deferred_reason is None and not unavailable else ())
            selected.append(Selection(suite, str(executable), tuple(sorted(reasons[name])), tuple(unavailable), jobs,
                                      suite_targets))
        if all_suites and not selected:
            raise TestPlanError(f"no suites declare tier {tier}")
        if selection is None and not (all_suites and not keyword):
            selection = _describe(suites, targets, changed_files, all_suites)
        if selection is not None and keyword:
            selection = f"{selection}, matching -k {keyword}"
        return TestPlan(str(self.repository), str(self.catalog), self.revision, tier,
                        tuple(selected), tuple(sorted(set(ignored))),
                        keyword=keyword, fail_fast=fail_fast, timeout_seconds=timeout_seconds, selection=selection,
                        changes=tuple(sorted({_relative(path) for path in changed_files or ()})))

    def plan_batch(
        self, name: str, *, tier: str | None = None, keyword: str | None = None, fail_fast: bool = False,
        timeout_seconds: float | None = None,
    ) -> TestPlan:
        """Plan a batch the catalog names; explicit arguments outrank its settings."""
        batch = self.batches.get(name)
        if batch is None:
            raise TestPlanError(f"unknown batch: {name}; the catalog names {', '.join(sorted(self.batches)) or 'none'}")
        plan = self.plan(suites=batch.suites, targets=batch.targets, tier=tier or batch.tier or "offline",
                         keyword=keyword, fail_fast=fail_fast or batch.fail_fast, timeout_seconds=timeout_seconds,
                         selection=f"batch {name}")
        return replace(plan, workers=batch.workers)

    def plan_rerun(
        self, rerun: Rerun, *, tier: str = "offline", keyword: str | None = None, fail_fast: bool = False,
        timeout_seconds: float | None = None,
    ) -> TestPlan:
        """Plan a rerun of an earlier dispatch's failures. Targets in files since removed are dropped."""
        targets = [target for target in rerun.targets
                   if (self.repository / target.split("::", 1)[0]).exists()]
        if not targets and not rerun.suites:
            raise TestPlanError(f"every failed test of run {rerun.run_id} is in a file since removed")
        pieces = [count_of(len(rerun.failing), "failed test") if rerun.failing else "", _names("whole", rerun.suites)]
        selection = f"{' and '.join(filter(None, pieces)) or 'targets'} from run {rerun.run_id}"
        if rerun.never_started:
            selection += f"; {_names('never started, not run', rerun.never_started)}"
        plan = self.plan(suites=rerun.suites, targets=targets, tier=tier, keyword=keyword, fail_fast=fail_fast,
                         timeout_seconds=timeout_seconds, selection=selection)
        return replace(plan, previous_failures=rerun.failing)

    def audit(self) -> list[Finding]:
        """Check the catalog against the repository's files and its tests' imports."""
        suites = [AuditSuite(s.id, s.paths, s.inputs, s.deferred_reason is not None) for s in self.suites.values()]
        return audit_catalog(self.repository, repository_files(self.repository), suites, roots=self.import_roots,
                             shared=self.global_inputs, ignored=self.ignored)

    def _select_changes(self, changed: Sequence[str]) -> tuple[list[str], dict[str, tuple[list[str], list[str]]]]:
        """Choose what changed files can affect: ignored paths, then shared policy, then imports, then inputs.

        A shared-policy change runs every suite. Otherwise a change selects the test files that import
        or name it, which narrows their suites. A change no test reaches selects whole suites whose
        inputs match it, and a change nothing covers selects every suite. Returns the ignored paths and,
        per suite, its reasons and the test files it narrows to, empty for the whole suite.
        """
        ignored: list[str] = []
        reasons: dict[str, list[str]] = {}
        whole: set[str] = set()
        files: dict[str, list[str]] = {}
        relevant: list[str] = []
        for raw in changed:
            path = _relative(raw)
            if any(fnmatch.fnmatchcase(path, pattern) for pattern in self.ignored):
                ignored.append(path)
            elif any(fnmatch.fnmatchcase(path, pattern) for pattern in self.global_inputs):
                for name in self.suites:
                    reasons.setdefault(name, []).append(f"shared policy: {path}")
                    whole.add(name)
            else:
                relevant.append(path)
        owners: dict[str, list[str]] = {}
        for suite in self.suites.values():
            for test, _ in _test_files(self.repository, suite.paths):
                owners.setdefault(test, []).append(suite.id)
        reached = ImportGraph(self.repository, self.import_roots).reach(sorted(owners), relevant) if relevant else {}
        explained = {path for hits in reached.values() for path in hits}
        for test, hits in reached.items():
            chain = min(hits.values(), key=lambda found: (len(found), found))
            reason = f"changed: {test}" if len(chain) == 1 else f"reaches {chain[-1]}: {' > '.join(chain)}"
            for name in owners[test]:
                reasons.setdefault(name, []).append(reason)
                files.setdefault(name, []).append(test)
        for path in relevant:
            if path in explained:
                continue
            matched = [s.id for s in self.suites.values() if any(fnmatch.fnmatchcase(path, p) for p in s.inputs)]
            for name in matched or self.suites:
                reasons.setdefault(name, []).append(f"{'changed' if matched else 'unmapped change'}: {path}")
                whole.add(name)
        return ignored, {name: (why, [] if name in whole else files.get(name, [])) for name, why in reasons.items()}

    def _owner(self, path: str, within: Sequence[str]) -> Suite:
        """Find the one suite whose paths hold a test file."""
        if not (self.repository / path).exists():
            raise TestPlanError(f"test target not found: {path}")
        owners = [suite for suite in self.suites.values()
                  if (not within or suite.id in within)
                  and any(path == held or path.startswith(f"{held.rstrip('/')}/") for held in suite.paths)]
        if not owners:
            raise TestPlanError(f"no {'named ' if within else ''}suite owns test target: {path}")
        if len(owners) > 1:
            names = ", ".join(suite.id for suite in owners)
            raise TestPlanError(f"test target {path} belongs to several suites ({names}); name one with --suite")
        return owners[0]

    def run(
        self, plan: TestPlan, *, run_id: str | None = None, keep_workdir: bool = False,
        fail_fast: bool | None = None, keyword: str | None = None, timeout_seconds: float | None = None,
        runner: Callable[..., int] | None = None, workers: int | None = None, capture_output: bool = False,
        progress: Callable[[str], None] | None = None, session: str | None = None, isolate: bool = False,
        changed_lines: Mapping[str, Sequence[int]] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Run active suites once through the engine; report deferrals, missing prerequisites, and unstarted work.

        ``changed_lines``, from ``changed_line_numbers``, adds ``changed_lines`` to the report: which of
        those lines any job ran. It reports and never changes the run's status.

        ``timeout_seconds`` overrides each job's deadline; otherwise the plan's or suite's
        ``timeout_seconds``, then the catalog's ``default_timeout_seconds``, then the launcher default apply.
        ``workers`` overrides a batch's workers and the catalog's ``default_workers``; without any, jobs run one at a
        time. ``session`` is recorded so that later reruns and rollups can find this session's runs. ``isolate``
        gives every pooled job a fresh worker, for diagnosing state one job leaves for the next.
        A runner fault (unconfirmed process cleanup or a failed evidence write) stops admission and cancels
        running jobs regardless of ``fail_fast``. Rollups that do not reconcile also report ``error`` and exit 2.
        """
        if plan.repository != str(self.repository) or plan.catalog != str(self.catalog) or plan.revision != self.revision:
            raise TestPlanError("plan does not belong to this manager")
        if run_id is not None and not self.host.is_run_id(run_id):
            raise TestPlanError(f"not a run ID this repository makes: {run_id}")
        if workers is not None and workers < 1:
            raise TestPlanError("workers must be at least 1")
        effective_fail_fast = plan.fail_fast if fail_fast is None else fail_fast
        effective_keyword = plan.keyword if keyword is None else keyword
        effective_timeout = plan.timeout_seconds if timeout_seconds is None else timeout_seconds
        if effective_timeout is not None and not valid_limit(effective_timeout):
            raise TestPlanError("timeout must be a positive finite number of seconds")
        frozen_plan = replace(
            plan, keyword=effective_keyword, fail_fast=effective_fail_fast,
            timeout_seconds=effective_timeout,
        )
        started = time.monotonic()
        tree = working_tree_id(self.repository, scratch=self.host.trees)
        workspace = self.host.workspace(self.host.dispatch_project, "test-dispatch", run_id=run_id)
        pool = WorkerPool()
        pooled = _runner(self.host, run_unittest, pool=pool, worker_environment=workspace.child_environment(),
                         worker_logs=workspace.logs_dir, keyword=effective_keyword)
        dispatch = SuiteDispatch(
            self._planned_suites(frozen_plan, isolate=isolate), runner or _runner(self.host, run_pytest),
            self.repository, workspace.run_id,
            keep_workdir=keep_workdir, fail_fast=effective_fail_fast, capture_output=capture_output,
            progress=progress, runners={"unittest": pooled}, changed_lines=changed_lines,
        )
        budget = resolve_budget(len(dispatch.jobs), max_workers=workers if workers is not None else plan.workers,
                                preferred_workers=self.default_workers, reserved_cores=self.reserved_cores)
        pool.max_workers = max(1, budget.workers)
        policy: dict[str, object] = {
            "tier": frozen_plan.tier, "keyword": effective_keyword,
            "fail_fast": effective_fail_fast, "timeout_seconds": effective_timeout,
            "workers": budget.workers,
        }
        report: dict[str, Any] = {
            "plan": frozen_plan.to_dict(), "policy": policy, "run_id": workspace.run_id,
            "attempt_id": workspace.attempt_id, "results": dispatch.rows,
            **({"budget_warnings": list(budget.warnings)} if budget.warnings else {}),
            **({"selection": plan.selection} if plan.selection else {}),
            **({"session": session} if session else {}),
            **({"tree": tree} if tree else {}),
        }
        # Published first so a crash still accounts for every planned job.
        self._publish_dispatch(workspace, frozen_plan, {**report, "status": RUNNING})
        try:
            dispatch.run(budget)
            if changed_lines is not None:
                report["changed_lines"] = summarize_lines(changed_lines, dispatch.recorded_lines.values())
            if tree and working_tree_id(self.repository, scratch=self.host.trees) != tree:
                report["tree_changed"] = True
            elif tree:
                self._attach_escapes(report, frozen_plan, dispatch, tree)
            code, report["status"] = aggregate_status(str(row["status"]) for row in dispatch.rows)
            _attach_rollups(report, dispatch, started, budget.workers, plan.previous_failures)
            if "rollup_error" in report:
                code, report["status"] = FAULT_EXIT, "error"
            report["exit_code"] = code
            self._publish_dispatch(workspace, frozen_plan, report)
            if "evidence_error" in report:
                code, report["status"], report["exit_code"] = FAULT_EXIT, "error", FAULT_EXIT
            workspace.record_result(code)
            return code, report
        except BaseException:
            report["status"] = "interrupted"
            dispatch.mark_interrupted()
            _attach_rollups(report, dispatch, started, budget.workers, plan.previous_failures)
            workspace.record_interrupted()
            self._publish_dispatch(workspace, frozen_plan, report)
            raise
        finally:
            pool.close()
            # A failed evidence write keeps the workspace so the dispatch report still has a home.
            if keep_workdir or "evidence_error" in report:
                destination = workspace.reports_dir / "test-dispatch.json"
                try:
                    destination.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                except OSError as error:
                    print(f"test dispatch: could not write report: {error}", flush=True)
                else:
                    print(f"Test dispatch report: {destination}", flush=True)
            else:
                workspace.cleanup()

    def _job_specs(self, suite: Suite, targets: Sequence[str] = ()) -> tuple[JobSpec, ...]:
        """Plan one job per test file for a suite that splits, otherwise one job for the suite."""
        if targets:
            by_file: dict[str, list[str]] = {}
            for target in targets:
                by_file.setdefault(target.split("::", 1)[0], []).append(target)
            files = [(path, self._size(path)) for path in by_file]
            if suite.split == "file":
                return tuple(JobSpec(f"{suite.id}:{path}", tuple(by_file[path]), float(size)) for path, size in files)
            return (JobSpec(suite.id, tuple(targets), float(sum(size for _, size in files))),)
        files = _test_files(self.repository, suite.paths)
        if suite.split == "file" and files:
            return tuple(JobSpec(f"{suite.id}:{path}", (path,), float(size)) for path, size in files)
        return (JobSpec(suite.id, suite.paths, float(sum(size for _, size in files))),)

    def _size(self, path: str) -> int:
        target = self.repository / path
        return target.stat().st_size if target.is_file() else sum(size for _, size in _test_files(self.repository, [path]))

    def _planned_suites(self, plan: TestPlan, *, isolate: bool = False) -> list[PlannedSuite]:
        """Turn selections into the jobs to run, with their arguments, deadlines, and scheduling."""
        # A tier selects its own marker and none of the others; offline selects only the absence of all of them.
        excluded = [f"not {name}" for name in self.tiers if name not in {"offline", plan.tier}]
        marker = " and ".join(excluded if plan.tier == "offline" else [plan.tier, *excluded]) or None
        planned: list[PlannedSuite] = []
        for selection in plan.selections:
            suite = selection.suite
            if suite.deferred_reason is not None or selection.unavailable:
                planned.append(PlannedSuite(suite.id, deferred_reason=suite.deferred_reason,
                                            unavailable=selection.unavailable))
                continue
            timeout = plan.timeout_seconds if plan.timeout_seconds is not None else suite.timeout_seconds
            jobs = []
            for spec in selection.jobs:
                arguments = list(spec.paths)
                if suite.driver == "pytest":
                    arguments.extend(["-q", *(["-m", marker] if marker else [])])
                    if plan.keyword:
                        arguments.extend(["-k", plan.keyword])
                invocation = {
                    "interpreter": repository_relative(selection.interpreter, self.repository),
                    "arguments": list(arguments), "cwd": ".", "marker": marker if suite.driver == "pytest" else None,
                    "keyword": plan.keyword, "timeout_seconds": timeout, "driver": suite.driver,
                }
                jobs.append(SuiteJob(
                    spec.id, suite.id, suite.project, selection.interpreter, tuple(arguments), invocation,
                    timeout_seconds=timeout, estimated_cost=spec.estimated_cost,
                    # Only the offline tier is qualified to overlap; the others reach shared resources.
                    exclusive=suite.concurrency == "exclusive" or plan.tier != "offline",
                    locks=suite.locks, split=suite.split == "file", driver=suite.driver,
                    jobs_per_worker=1 if isolate else suite.jobs_per_worker,
                ))
            planned.append(PlannedSuite(suite.id, jobs=tuple(jobs)))
        return planned

    def _attach_escapes(self, report: dict[str, Any], plan: TestPlan, dispatch: SuiteDispatch, tree: str) -> None:
        """Compare with earlier runs on the same tree and record escapes. History only warns when it fails."""
        failing = [(job.suite, str(case["id"]), case.get("message")) for job in dispatch.jobs
                   for case in dispatch.cases.get(job.id, ()) if case.get("outcome") in ("failed", "error")]
        evidence = self.host.results
        try:
            escapes = find_escapes(plan.to_dict(), report["run_id"], tree, failing, evidence)
            if escapes:
                record_escapes(evidence, escapes)
        except (OSError, ValueError, KeyError) as error:
            print(f"test dispatch: could not check for escapes: {error}", file=sys.stderr, flush=True)
            return
        if escapes:
            report["escapes"] = escapes[:REPORT_LIMIT]
            report["escapes_omitted"] = max(0, len(escapes) - REPORT_LIMIT)

    def _publish_dispatch(self, workspace: Workspace, plan: TestPlan, report: dict[str, Any]) -> None:
        """Retain dispatch evidence; a failed write is left on ``report`` as a runner fault."""
        try:
            published = self.host.publish(workspace.run_id, workspace.attempt_id,
                                          {**report, "plan": plan.to_evidence(), "kind": "test.dispatch"})
        except (OSError, ValueError) as error:
            report["evidence_error"] = str(error)
            print(f"test dispatch: could not retain test evidence: {error}", flush=True)
        else:
            report["report_path"] = repository_relative(published, self.repository)


def _attach_rollups(
    report: dict[str, Any], dispatch: SuiteDispatch, started: float, workers: int, previous_failures: Sequence[str],
) -> None:
    """Compile rollups onto ``report``; a failure to reconcile is left there as ``rollup_error``."""
    try:
        report["rollups"] = batch_rollups(dispatch.rows, dispatch.cases, workers=workers,
                                          elapsed_seconds=round(time.monotonic() - started, 3),
                                          previous_failures=previous_failures,
                                          warnings=[row for rows in dispatch.warnings.values() for row in rows],
                                          warnings_omitted=sum(dispatch.warnings_omitted.values()))
    except RollupError as error:
        report["rollup_error"] = str(error)


def _known_fields(record: Mapping[str, object], known: frozenset[str], label: str) -> None:
    """Refuse a field nothing reads, which is usually a mistake that would otherwise pass silently."""
    unknown = sorted(set(record) - known)
    if unknown:
        raise TestPlanError(f"{label} has unknown fields: {', '.join(unknown)}")


def _pools(raw: object) -> Pools:
    """Read the catalog's retention. Keeping everything waits for a decision about secrets in test output."""
    if not isinstance(raw, dict) or set(raw) - {"detail", "whole_runs", "focused_runs"}:
        raise TestPlanError("retention holds only detail, whole_runs, and focused_runs")
    detail = raw.get("detail", Pools.detail)
    if detail not in DETAIL_LEVELS:
        raise TestPlanError(f"retention detail must be one of {', '.join(DETAIL_LEVELS)}")
    return Pools(_whole_number(raw, "whole_runs", Pools.whole_runs, minimum=1),
                 _whole_number(raw, "focused_runs", Pools.focused_runs, minimum=1), detail)


def _batches(raw: object, suites: Mapping[str, Suite], tiers: Sequence[str]) -> dict[str, Batch]:
    """Read the catalog's named batches; their targets are checked when one is planned."""
    if not isinstance(raw, dict):
        raise TestPlanError("batches must be an object")
    batches: dict[str, Batch] = {}
    for name, record in raw.items():
        name_of(name, "batch")
        if not isinstance(record, dict):
            raise TestPlanError(f"batch must be an object: {name}")
        unknown = set(record) - {"description", "suites", "targets", "workers", "fail_fast", "tier"}
        if unknown:
            raise TestPlanError(f"batch {name} has unknown fields: {', '.join(sorted(unknown))}")
        names = _strings(record.get("suites", []), "batch suites", allow_empty=True)
        targets = _strings(record.get("targets", []), "batch targets", allow_empty=True)
        if not names and not targets:
            raise TestPlanError(f"batch selects nothing: {name}")
        if set(names) - suites.keys():
            raise TestPlanError(f"batch {name} names an unknown suite")
        workers = record["workers"] if "workers" in record else None
        if workers is not None and _whole_number(record, "workers", 1, minimum=1) != workers:
            raise TestPlanError(f"batch {name} has invalid workers")
        fail_fast = record.get("fail_fast", False)
        tier = record.get("tier")
        if type(fail_fast) is not bool or (tier is not None and tier not in tiers):
            raise TestPlanError(f"batch {name} has invalid fail_fast or tier")
        description = record.get("description", "")
        if not isinstance(description, str):
            raise TestPlanError(f"batch {name} has an invalid description")
        batches[name] = Batch(name, names, targets, description, workers, fail_fast, tier)
    return batches


def _target(value: str) -> str:
    """Normalize a test file or test ID, leaving anything after ``::`` as pytest spells it."""
    path, separator, rest = value.partition("::")
    return f"{_relative(path.removeprefix('./').removeprefix('.' + chr(92)))}{separator}{rest}"


def _describe(
    suites: Sequence[str], targets: Sequence[str], changed_files: Sequence[str] | None, all_suites: bool,
) -> str:
    """Say what a plan selected, for a receipt that must not read as a full run."""
    if all_suites:
        return "all suites"
    if changed_files is not None:
        return f"changes in {count_of(len(changed_files), 'file')}"
    pieces = [_names("suites", suites), count_of(len(targets), "target") if targets else ""]
    return " and ".join(filter(None, pieces))


def count_of(number: int, noun: str) -> str:
    """Spell a count with its noun in the right number."""
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _names(label: str, names: Sequence[str]) -> str:
    shown = ", ".join(names[:4])
    return f"{label} {shown}{f' and {len(names) - 4} more' if len(names) > 4 else ''}" if names else ""


def _test_files(repository: Path, paths: Sequence[str]) -> list[tuple[str, int]]:
    """Expand suite paths into repository-relative test files and their sizes."""
    files: list[tuple[str, int]] = []
    for raw in paths:
        target = repository / raw
        if target.is_file():
            files.append((raw, target.stat().st_size))
        elif target.is_dir():
            files.extend((repository_relative(path, repository), path.stat().st_size)
                         for path in sorted(target.rglob("test_*.py")))
    return files


def _whole_number(record: Mapping[str, object], key: str, default: int, *, minimum: int) -> int:
    value = record.get(key, default)
    if type(value) is not int or value < minimum:
        raise TestPlanError(f"{key} must be an integer of at least {minimum}")
    return value


def _strings(value: object, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (not value and not allow_empty) or any(not isinstance(v, str) or not v for v in value):
        raise TestPlanError(f"{label} must be a list of nonempty strings")
    return tuple(value)


def _runner(host: Host, launch: Callable[..., int], **bound: Any) -> Callable[..., int]:
    """Fit a launcher to dispatch's call, whose first argument is the repository the host already holds."""
    return lambda repository, **options: launch(host, **bound, **options)


def name_of(value: object, label: str) -> str:
    """Check a name the catalog or a caller gives, which ends up in paths: a suite, project, batch, or session."""
    if not isinstance(value, str) or _NAME.fullmatch(value) is None or value in {".", ".."}:
        raise TestPlanError(f"{label} contains unsupported characters")
    return value



def _tier_names(raw: object) -> tuple[str, ...]:
    """Read the catalog's tiers, the first of which must be offline, the default."""
    tiers = _strings(raw, "tiers")
    if tiers[0] != "offline" or len(set(tiers)) != len(tiers):
        raise TestPlanError("tiers must start with offline and name each tier once")
    for tier in tiers:
        name_of(tier, "tier")
    return tiers


def _contained(root: Path, candidate: Path) -> Path:
    """Resolve a catalog path and refuse one outside the repository."""
    resolved = (root / candidate.expanduser()).resolve()
    if not resolved.is_relative_to(root):
        raise TestPlanError(f"catalog path escapes the repository: {candidate}")
    return resolved


def _relative(value: str) -> str:
    text = value.replace("\\", "/")
    if not text or text.startswith("/") or ":" in text or any(p in ("", ".", "..") for p in text.split("/")):
        raise TestPlanError(f"expected a repository-relative path: {value}")
    return text
