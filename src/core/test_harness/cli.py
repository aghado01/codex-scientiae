"""Plan and run tests: suites, targets, batches, failures, a session's focus, or an explicit pytest slice; or audit
the catalog.

A repository calls ``main`` with its host and defaults, so this module names no repository of its own.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path

from ..batch_engine.executor import valid_limit
from ..batch_engine.rollups import limited
from .attempts import run_pytest
from .audit import format_audit
from .case_rollups import AXES, format_overview, format_receipt, format_rollup
from .changes import changed_line_numbers, changed_paths
from .escapes import format_escapes, read_escapes
from .evidence import repository_relative
from .focus import clear_focus, read_focus, write_focus
from .host import Host, compile_attempts, sweep
from .manager import FAULT_EXIT, TestManager, TestPlan, count_of, name_of
from .rerun import rerun_from_run
from .run_file import Pools, RunFile, find_run
from .run_views import format_case, format_output, format_search

DEFAULT_SESSION = "default"


def _handle(report: dict[str, object], command: str) -> str:
    if "report_path" not in report:
        return "Evidence was not retained; see the test dispatch report above."
    return f"Details: {command} --rollup --run-id {report['run_id']}"


def _progress(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _show_rollup(
    place: Host, axis: str, *, run_id: str | None, limit: int, as_json: bool, session: str | None,
) -> int:
    """Print rollups recorded for the newest run, ``run_id``, or a session's newest run, without running tests."""
    path = _find_run(place, run_id, session)
    if path is None:
        print("test launcher: no test evidence found", file=sys.stderr)
        return 2
    report = RunFile(path).summary()
    location = repository_relative(path, place.repository)
    if "rollups" not in report:
        print(f"test launcher: this report holds no rollups: {location}", file=sys.stderr)
        return 2
    if as_json:
        rollups = report["rollups"]
        print(json.dumps(rollups if axis == "overview" else limited(rollups.get(axis, {}), limit), indent=2))
        return 0
    print(format_overview(report) if axis == "overview" else format_rollup(report, axis, limit=limit))
    print(f"Report: {location}")
    return 0


def _find_run(place: Host, run_id: str | None, session: str | None) -> Path | None:
    if run_id is not None and not place.is_run_id(run_id):
        raise ValueError(f"not a run ID this repository makes: {run_id}")
    # What a dead controller left becomes readable here rather than waiting for the next run's sweep.
    sweep(place, retain=False)
    return find_run(place.results, run_id=run_id, session=None if run_id else session)


def _show_view(place: Host, args: argparse.Namespace, session: str | None) -> int:
    """Print one case, one job's output, or search results from a run file, without running tests."""
    path = _find_run(place, args.run_id, session)
    if path is None:
        print("test launcher: no test evidence found", file=sys.stderr)
        return 2
    run = RunFile(path)
    if args.case is not None:
        print(format_case(run, args.case, limit=args.limit))
    elif args.search is not None:
        print(format_search(run, args.search, limit=args.limit))
    else:
        print(format_output(run, args.output or None, limit=args.limit, from_line=args.from_line))
    return 0


def _finalize(
    place: Host, report: dict[str, object], attempts: Sequence[str], pools: Pools,
) -> dict[str, object] | None:
    """Compile an invocation into its run file and apply retention. Retention problems only warn."""
    try:
        compiled = compile_attempts(place, run_id=str(report["run_id"]), attempt_ids=attempts, pools=pools)
    except (OSError, ValueError, KeyError) as error:
        print(f"test launcher: could not compile the run file: {error}", file=sys.stderr)
        return None
    try:
        sweep(place, pools=pools)
    except (OSError, ValueError) as error:
        print(f"test launcher: retention skipped: {error}", file=sys.stderr)
    return {**compiled.report, "report_path": repository_relative(compiled.path, place.repository)}


def _select(
    manager: TestManager, args: argparse.Namespace, targets: Sequence[str], session: str | None,
) -> TestPlan | int:
    """Resolve the selection flags into a plan, or an exit code when there is nothing to run."""
    common = {"keyword": args.keyword, "fail_fast": args.fail_fast, "timeout_seconds": args.timeout}
    if args.batch:
        return manager.plan_batch(args.batch, tier=args.tier, **common)
    tier = args.tier or "offline"
    if args.failed:
        sweep(manager.host, retain=False)
        path = find_run(manager.host.results, session=session, dispatch_only=True)
        if path is None:
            print("test launcher: no earlier dispatch to rerun", file=sys.stderr)
            return 2
        rerun = rerun_from_run(RunFile(path))
        if rerun.empty:
            note = f"; never started: {', '.join(rerun.never_started)}" if rerun.never_started else ""
            print(f"No failures to rerun from run {rerun.run_id}{note}.")
            return 0
        return manager.plan_rerun(rerun, tier=tier, **common)
    if args.focus:
        name = session or DEFAULT_SESSION
        focus = read_focus(manager.host.focus, name)
        if not focus:
            print(f"test launcher: session {name} has no focus; set one with --set-focus -- <targets>", file=sys.stderr)
            return 2
        return manager.plan(targets=focus, tier=tier, selection=f"focus of session {name}, {count_of(len(focus), 'target')}",
                            **common)
    if args.suite or targets or args.all:
        return manager.plan(suites=args.suite or (), targets=targets, targets_within_suites=bool(args.suite),
                            all_suites=args.all, tier=tier, **common)
    return manager.plan(changed_files=changed_paths(manager.repository, since=args.since), tier=tier, **common)


def _update_focus(manager: TestManager, args: argparse.Namespace, targets: Sequence[str], session: str | None) -> int:
    """Save or forget a session's focus, checking that every target has an owning suite."""
    directory = manager.host.focus
    name = session or DEFAULT_SESSION
    if args.clear_focus:
        print(f"Focus of session {name} {'cleared' if clear_focus(directory, name) else 'was already empty'}.")
        return 0
    plan = manager.plan(targets=targets, tier=args.tier or "offline")
    write_focus(directory, name, [target for selection in plan.selections for target in selection.targets])
    print(f"Focus of session {name}: {count_of(len(targets), 'target')} in {count_of(len(plan.selections), 'suite')}.")
    return 0


def main(
    argv: Sequence[str] | None = None, *, host: Callable[[Path, Path], Host], repository: Path, catalog: Path,
    command: str,
) -> int:
    """Run the command line for a repository: ``host`` builds its host from ``--repository`` and ``--catalog``,
    whose defaults are ``repository`` and ``catalog``, and ``command`` is how a receipt says to call this again."""
    parser = argparse.ArgumentParser(prog=command, description=__doc__)
    parser.add_argument("--repository", type=Path, default=repository,
                        help="repository root; defaults to this checkout")
    parser.add_argument("--project", help="artifact owner for an explicit pytest slice after --")
    parser.add_argument("--catalog", type=Path, default=catalog)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--suite", action="append", help="declared suite; repeat to select several")
    selection.add_argument("--changed", action="store_true", help="select changes against HEAD (default)")
    selection.add_argument("--since", help="include changes since this Git commit/ref")
    selection.add_argument("--all", action="store_true", help="select every suite in the tier")
    selection.add_argument("--batch", help="select a batch the catalog names")
    selection.add_argument("--failed", action="store_true", help="rerun the failures of the last dispatch")
    selection.add_argument("--focus", action="store_true", help="select this session's saved targets")
    parser.add_argument("--tier", help="test tier the catalog names; offline unless a batch sets one")
    parser.add_argument("--session", help="name this session in a shared checkout; defaults to TEST_SESSION")
    parser.add_argument("--set-focus", action="store_true", help="save the targets after -- as this session's focus")
    parser.add_argument("--clear-focus", action="store_true", help="forget this session's focus")
    parser.add_argument("--plan", action="store_true", help="print selection and prerequisites without running tests")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("-k", "--keyword", help="filter tests within the selected suites")
    parser.add_argument("--cwd", default=".", help="test working directory inside the repository")
    parser.add_argument("--run-id", help="existing execution UUID; otherwise mint a new run")
    parser.add_argument("--keep-workdir", action="store_true")
    parser.add_argument("--timeout", type=float, help="job deadline in seconds; overrides catalog limits")
    parser.add_argument("--workers", type=int, help="jobs to run at once; overrides the catalog's default_workers")
    parser.add_argument("--stream", action="store_true",
                        help="let child output reach the console; runs one job at a time unless --workers is given")
    parser.add_argument("--isolate", action="store_true", help="give every pooled job a fresh worker")
    parser.add_argument("--check-lines", action="store_true",
                        help="with a change selection, report which changed lines the selected tests ran")
    parser.add_argument("--rollup", nargs="?", const="overview", choices=("overview", *AXES),
                        help="show rollups of the newest run or --run-id without running tests")
    parser.add_argument("--case", help="show a case of the newest run or --run-id, by test ID or part of one")
    parser.add_argument("--output", nargs="?", const="", help="show a job's retained output, or list which jobs have some")
    parser.add_argument("--search", help="find lines in the failing cases and retained output of a run")
    parser.add_argument("--escapes", action="store_true",
                        help="list failing tests that a change run on the same working tree did not select")
    parser.add_argument("--audit", action="store_true",
                        help="check the catalog against the repository's files and test imports; exit 1 on a high finding")
    parser.add_argument("--limit", type=int, default=20, help="entries or lines these views show")
    parser.add_argument("--from-line", type=int, help="where --output starts; its end by default")
    parser.add_argument("--json", action="store_true", help="print the full dispatch report or rollup as JSON")
    parser.add_argument("arguments", nargs=argparse.REMAINDER,
                        help="test files or IDs, which narrow the suites that own them; pytest arguments with --project")
    args = parser.parse_args(argv)
    arguments = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
    if args.timeout is not None and not valid_limit(args.timeout):
        parser.error("--timeout must be a positive finite number of seconds")
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")
    selected = (args.suite or args.changed or args.since or args.all or args.batch or args.failed or args.focus)
    views = [view for view in (args.rollup, args.case, args.output, args.search, args.escapes or None)
             if view is not None]
    if len(views) > 1:
        parser.error("use one of --rollup, --case, --output, --search, and --escapes")
    if views and (args.project or selected or args.plan or args.workers or args.stream or arguments):
        parser.error("--rollup, --case, --output, --search, and --escapes read recorded results; they take only "
                     "--run-id, --session, and --limit")
    if args.audit and (views or args.project or selected or args.plan or args.workers or args.stream or arguments
                       or args.set_focus or args.clear_focus or args.run_id):
        parser.error("--audit reads the catalog and the repository; it takes only --limit and --json")
    if args.check_lines and (args.suite or args.all or args.batch or args.failed or args.focus or args.project
                             or arguments or views or args.audit or args.plan):
        parser.error("--check-lines checks a change selection: --changed, --since, or no selector")
    if (args.set_focus or args.clear_focus) and (args.project or selected or args.plan or args.workers or args.stream):
        parser.error("--set-focus and --clear-focus only change the saved focus")
    if args.project is None and args.cwd != ".":
        parser.error("managed suites own their cwd; use an explicit --project slice")
    if args.project is None and any(argument.startswith("-") for argument in arguments):
        parser.error("managed suites own their pytest options; use -k or an explicit --project slice")
    if args.project is None and arguments and (args.changed or args.since or args.all or args.batch or args.failed or args.focus):
        parser.error("test targets narrow suites; they do not combine with other selections")
    if args.set_focus and not arguments:
        parser.error("name the targets after -- for --set-focus")
    try:
        session = args.session or os.environ.get("TEST_SESSION") or None
        if session is not None:
            name_of(session, "session")
        place = host(args.repository, args.catalog)
        if args.audit:
            findings = TestManager(place).audit()
            print(json.dumps([asdict(finding) for finding in findings], indent=2) if args.json
                  else format_audit(findings, limit=args.limit))
            return 1 if any(finding.confidence == "high" for finding in findings) else 0
        if args.rollup is not None:
            return _show_rollup(place, args.rollup, run_id=args.run_id, limit=args.limit, as_json=args.json,
                                session=session)
        if args.escapes:
            rows = read_escapes(place.results)
            print(json.dumps(rows, indent=2) if args.json else format_escapes(rows, limit=args.limit))
            return 0
        if views:
            return _show_view(place, args, session)
        if args.project is None:
            manager = TestManager(place)
            if args.set_focus or args.clear_focus:
                return _update_focus(manager, args, arguments, session)
            plan = _select(manager, args, arguments, session)
            if isinstance(plan, int):
                return plan
            if args.plan:
                print(json.dumps(plan.to_dict(), indent=2))
                return 0
            lines = changed_line_numbers(args.repository, since=args.since) if args.check_lines else None
            code, report = manager.run(plan, run_id=args.run_id, keep_workdir=args.keep_workdir,
                                       workers=args.workers or (1 if args.stream else None),
                                       capture_output=not args.stream, session=session, isolate=args.isolate,
                                       progress=_progress if sys.stderr.isatty() else None, changed_lines=lines)
            attempts = [str(row["attempt_id"]) for row in report["results"] if row.get("attempt_id")]
            compiled = _finalize(place, report, [*attempts, str(report["attempt_id"])], manager.pools)
            if compiled is None:
                code, report["status"] = FAULT_EXIT, "error"
                report["evidence_error"] = "could not compile the run file"
            else:
                report = {**report, **compiled}
            if args.json:
                print(json.dumps({key: value for key, value in report.items() if key != "plan"}, indent=2))
            else:
                print(format_receipt(report, handle=_handle(report, command)))
            return code
        if (selected or args.plan or args.tier or args.keyword or args.fail_fast or args.workers or args.stream
                or args.session or args.isolate):
            parser.error("use catalog dispatch or an explicit --project slice, not both")
        if not arguments:
            parser.error("name a suite after -- for an explicit --project slice")
        seen: dict[str, object] = {}
        code = run_pytest(
            place,
            project=args.project,
            arguments=arguments,
            working_directory=args.cwd,
            run_id=args.run_id,
            keep_workdir=args.keep_workdir,
            timeout_seconds=args.timeout,
            execution_observer=seen.update,
        )
        if seen.get("attempt_id") and _finalize(place, dict(seen), [str(seen["attempt_id"])], Pools()) is None:
            return code or FAULT_EXIT
        return code
    except (ValueError, OSError) as error:
        parser.exit(2, f"test launcher: {error}\n")
