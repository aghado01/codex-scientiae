"""The batch engine on jobs that are not tests: plans, budgets, the greedy queue, and child supervision."""

from __future__ import annotations

import ast
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from core.batch_engine import fake_child
from core.batch_engine.batch_queue import Cancelled, Outcome, Stop, run_plan
from core.batch_engine.pool import WorkerPool, WorkerSpec, pooled_job
from core.batch_engine.budget import resolve_budget
from core.batch_engine.capture import Capture
from core.batch_engine.executor import _ChildSlot, _enter_child, _leave_child, _resource_usage, run_child
from core.batch_engine.plan import Job, PlanError, build_plan
from core.batch_engine.process import process_job
from core.testing import pid_is_running as _pid_is_running

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "src/core/batch_engine"


def _job(job_id: str, work=None, **fields) -> Job:
    return Job(job_id, work or (lambda context: job_id), **fields)


def _fake(*arguments: str) -> list[str]:
    return [sys.executable, str(fake_child.CHILD), *arguments]


def _stopped(pid: int) -> bool:
    return _pid_is_running(pid) is False


def _wait_for(condition, *, seconds: float = 60.0) -> bool:
    limit = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= limit:
            return False
        time.sleep(0.01)
    return True


def test_engine_imports_only_the_standard_library_and_knows_nothing_of_its_consumers():
    offenders = []
    for path in sorted(ENGINE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level:
                if node.level != 1:
                    offenders.append(f"{path.name}: relative import outside the package")
                continue
            names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            offenders.extend(f"{path.name}: {name}" for name in names
                             if name.split(".")[0] not in sys.stdlib_module_names)
    assert offenders == []


def test_plan_reports_every_problem_before_any_work_starts(tmp_path):
    ran = []
    bad = [
        _job("paper-a", lambda context: ran.append("a"), writes=(tmp_path / "out",)),
        _job("PAPER-A", lambda context: ran.append("b")),
        _job(" ", lambda context: ran.append("c")),
        _job("paper-b", estimated_cost=-1.0),
        _job("paper-c", estimated_cost=float("inf")),
        _job("paper-d", locks=(" ",)),
        _job("paper-e", writes=(tmp_path / "out",)),
        _job("paper-f", writes=(tmp_path / "out" / "nested.txt",)),
    ]
    with pytest.raises(PlanError) as caught:
        build_plan(bad)
    text = "; ".join(caught.value.errors)
    for expected in ("duplicate job ID: PAPER-A", "must not be blank", "paper-b", "paper-c", "lock names",
                     "write the same path", "paper-f writes"):
        assert expected in text
    assert ran == []


def test_plan_offers_higher_cost_first_then_exclusive_jobs_and_keeps_caller_order():
    plan = build_plan([
        _job("small", estimated_cost=1), _job("alone", estimated_cost=99, exclusive=True),
        _job("large", estimated_cost=10), _job("tie", estimated_cost=1),
    ])
    assert [job.id for job in plan.jobs] == ["small", "alone", "large", "tie"]
    assert [plan.jobs[index].id for index in plan.dispatch_order] == ["large", "small", "tie", "alone"]


@pytest.mark.parametrize("arguments,workers,policy", [
    ({"item_count": 40, "logical_cores": 18}, 16, "auto"),
    ({"item_count": 40, "logical_cores": 18, "reserved_cores": 0}, 18, "auto"),
    ({"item_count": 40, "logical_cores": 2, "reserved_cores": 8}, 1, "auto"),
    ({"item_count": 40, "logical_cores": 18, "preferred_workers": 3}, 3, "preferred"),
    ({"item_count": 40, "logical_cores": 4, "preferred_workers": 3}, 2, "preferred"),
    ({"item_count": 2, "logical_cores": 18, "preferred_workers": 3}, 2, "preferred"),
    ({"item_count": 40, "logical_cores": 18, "max_workers": 5, "preferred_workers": 3}, 5, "explicit"),
    ({"item_count": 40, "logical_cores": 18, "min_items_per_worker": 20}, 2, "auto"),
    ({"item_count": 0, "logical_cores": 18}, 0, "auto"),
])
def test_budget_resolves_workers(arguments, workers, policy):
    budget = resolve_budget(**arguments)
    assert (budget.workers, budget.policy) == (workers, policy)


def test_explicit_budget_above_the_core_count_warns_and_stands():
    budget = resolve_budget(40, max_workers=32, logical_cores=18)
    assert budget.workers == 32 and "exceeds logical cores" in budget.warnings[0]
    with pytest.raises(ValueError, match="max_workers"):
        resolve_budget(1, max_workers=0)
    with pytest.raises(ValueError, match="preferred_workers"):
        resolve_budget(1, preferred_workers=0)


def test_queue_is_greedy_up_to_its_budget_and_returns_results_in_plan_order():
    gate = threading.Barrier(3, timeout=60)
    running, peak, lock = [0], [0], threading.Lock()

    def work(context):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        if context.job.id in ("a", "b", "c"):
            gate.wait()
        with lock:
            running[0] -= 1
        return context.job.id.upper()

    plan = build_plan([_job(name, work, estimated_cost=cost)
                       for name, cost in (("d", 1), ("a", 4), ("b", 3), ("c", 2), ("e", 0))])
    batch = run_plan(plan, workers=3)
    assert [result.id for result in batch.results] == ["d", "a", "b", "c", "e"]
    assert [result.value for result in batch.results] == ["D", "A", "B", "C", "E"]
    assert peak[0] == 3 and batch.workers == 3 and batch.cleanup == "confirmed"
    assert batch.summary == {"succeeded": 5}
    assert sorted(result.dispatch_index for result in batch.results) == [0, 1, 2, 3, 4]
    assert batch.results[1].dispatch_index == 0


def test_serial_is_one_worker_in_dispatch_order():
    order = []
    plan = build_plan([_job(name, lambda context: order.append(context.job.id), estimated_cost=cost)
                       for name, cost in (("low", 1), ("high", 2))])
    assert run_plan(plan, workers=1).workers == 1
    assert order == ["high", "low"]


def test_locks_and_exclusive_jobs_do_not_overlap():
    active: set[str] = set()
    seen: dict[str, frozenset[str]] = {}
    lock = threading.Lock()

    def work(context):
        with lock:
            seen[context.job.id] = frozenset(active)
            active.add(context.job.id)
        time.sleep(0.05)
        with lock:
            active.discard(context.job.id)

    plan = build_plan([
        _job("locked-a", work, locks=("docker",)), _job("locked-b", work, locks=("docker",)),
        _job("free", work), _job("alone", work, exclusive=True),
    ])
    batch = run_plan(plan, workers=3)
    assert batch.summary == {"succeeded": 4}
    assert seen["alone"] == frozenset()
    assert "locked-a" not in seen["locked-b"] and "locked-b" not in seen["locked-a"]
    assert batch.results[3].dispatch_index == 3


def test_a_job_failure_is_data_and_siblings_still_run():
    def explode(context):
        raise RuntimeError("no such package")

    batch = run_plan(build_plan([_job("bad", explode), _job("good"),
                                 _job("verdict", lambda context: Outcome("timed_out", 7, "too slow"))]), workers=2)
    assert [(r.id, r.state) for r in batch.results] == [("bad", "failed"), ("good", "succeeded"), ("verdict", "timed_out")]
    assert batch.results[0].error == "RuntimeError: no such package"
    assert (batch.results[2].value, batch.results[2].error) == (7, "too slow")


def test_stop_closes_admission_and_lets_running_jobs_finish():
    started = threading.Event()
    release = threading.Event()

    def slow(context):
        started.set()
        assert release.wait(60)
        return "finished"

    def fails(context):
        assert started.wait(60)
        return "failed"

    plan = build_plan([_job("running", slow, estimated_cost=3), _job("trigger", fails, estimated_cost=2),
                       _job("unstarted", estimated_cost=1)])

    def on_result(result):
        release.set()
        return Stop("fail-fast") if result.value == "failed" else None

    batch = run_plan(plan, workers=2, on_result=on_result)
    states = {result.id: result.state for result in batch.results}
    assert states == {"running": "succeeded", "trigger": "succeeded", "unstarted": "not_started"}
    assert batch.stop_reason == "fail-fast" and batch.results[2].dispatch_index is None
    assert batch.results[2].error == "fail-fast"


def test_stop_can_cancel_running_jobs():
    started = threading.Event()

    def waits(context):
        started.set()
        if context.cancel.wait(60):
            raise Cancelled("cancelled with the batch")

    def faults(context):
        assert started.wait(60)
        return "fault"

    plan = build_plan([_job("waiting", waits, estimated_cost=2), _job("trigger", faults, estimated_cost=1)])
    batch = run_plan(plan, workers=2, on_result=lambda r: Stop("runner fault", cancel_running=True) if r.value == "fault" else None)
    assert batch.results[0].state == "cancelled" and batch.results[0].error == "cancelled with the batch"
    assert batch.stop_reason == "runner fault"


def test_interruption_inside_a_job_cancels_siblings_and_reaches_the_caller():
    cancelled = []
    started = threading.Event()

    def waits(context):
        started.set()
        cancelled.append(context.cancel.wait(60))

    def interrupts(context):
        assert started.wait(60)
        raise KeyboardInterrupt

    plan = build_plan([_job("waiting", waits, estimated_cost=3), _job("interrupt", interrupts, estimated_cost=2),
                       _job("unstarted", estimated_cost=1)])
    with pytest.raises(KeyboardInterrupt):
        run_plan(plan, workers=2)
    assert cancelled == [True]


def test_empty_plan_needs_no_workers():
    batch = run_plan(build_plan([]), workers=0)
    assert batch.results == () and batch.summary == {} and batch.cleanup == "confirmed"


def test_paper_batch_runs_as_process_jobs_with_captured_output_and_mixed_verdicts(tmp_path):
    jobs = [
        process_job(f"paper-{number}", _fake("--stdout-bytes", "2000", "--stderr-bytes", "100", "--exit", str(code)),
                    cwd=tmp_path, env=os.environ, timeout_seconds=300,
                    capture=Capture(tmp_path / f"paper-{number}" / "stdout.txt", tmp_path / f"paper-{number}" / "stderr.txt"),
                    metadata={"paper": number})
        for number, code in ((1, 0), (2, 3), (3, 0))
    ]
    batch = run_plan(build_plan(jobs), workers=2)
    assert [result.state for result in batch.results] == ["succeeded", "failed", "succeeded"]
    assert batch.results[1].error == "exited with code 3"
    execution = batch.results[0].value
    assert execution.capture["stdout"]["observed_bytes"] == 2000 and not execution.capture["stdout"]["truncated"]
    assert execution.capture["stderr"]["retained_bytes"] == 100
    assert (tmp_path / "paper-1/stdout.txt").stat().st_size == 2000


def test_two_jobs_cannot_declare_the_same_output(tmp_path):
    shared = Capture(tmp_path / "out.txt")
    with pytest.raises(PlanError, match="write the same path"):
        build_plan([process_job(name, _fake(), cwd=tmp_path, env=os.environ, timeout_seconds=300, capture=shared)
                    for name in ("one", "two")])


def test_flooding_child_finishes_without_blocking_and_retained_output_is_bounded(tmp_path):
    output = tmp_path / "output.txt"
    limit = 64 * 1024
    observed = 3 * 1024 * 1024
    execution = run_child(_fake("--stdout-bytes", str(observed), "--stderr-bytes", "4096"), cwd=tmp_path,
                          env=os.environ, timeout_seconds=300, grace_seconds=5, reap_seconds=30,
                          capture=Capture(output, limit_bytes=limit))
    assert (execution.trigger, execution.returncode) == ("exit", 0)
    facts = execution.capture["stdout"]
    assert facts["observed_bytes"] == observed + 4096 and facts["truncated"] is True
    assert facts["retained_bytes"] == output.stat().st_size <= limit
    assert b"[output truncated by the controller]" in output.read_bytes()


class _ReadyClock:
    """Monotonic time that starts once a child is ready, so a slow start cannot spend its deadline."""

    sleep = staticmethod(time.sleep)

    def __init__(self, ready: Path, *, patience: float = 300.0) -> None:
        self._ready = ready
        self._give_up = time.monotonic() + patience
        self._origin: float | None = None

    def monotonic(self) -> float:
        if self._origin is None:
            if not self._ready.exists() and time.monotonic() < self._give_up:
                return 0.0
            self._origin = time.monotonic()
        return time.monotonic() - self._origin


def test_deadline_stops_a_resisting_child_and_its_descendant(tmp_path, monkeypatch):
    pids, ready = tmp_path / "pids.txt", tmp_path / "ready"
    monkeypatch.setattr("core.batch_engine.executor.time", _ReadyClock(ready))
    execution = run_child(_fake("--resist", "--descendant-pids", str(pids), "--ready", str(ready), "--sleep", "600"),
                          cwd=tmp_path, env=os.environ, timeout_seconds=1, grace_seconds=0.2, reap_seconds=30,
                          capture=Capture(tmp_path / "output.txt"))
    assert execution.trigger == "deadline" and execution.actions
    assert all(_stopped(int(pid)) for pid in pids.read_text(encoding="utf-8").split())


def test_cancel_stops_a_child_and_reports_it(tmp_path):
    ready = tmp_path / "ready"
    cancel = threading.Event()

    def cancel_when_ready():
        assert _wait_for(ready.exists)
        cancel.set()

    watcher = threading.Thread(target=cancel_when_ready, daemon=True)
    watcher.start()
    pids = tmp_path / "pids.txt"
    execution = run_child(_fake("--descendant-pids", str(pids), "--ready", str(ready), "--sleep", "600"), cwd=tmp_path,
                          env=os.environ, timeout_seconds=600, grace_seconds=1, reap_seconds=30, cancel=cancel,
                          capture=Capture(tmp_path / "output.txt"))
    watcher.join(60)
    assert execution.trigger == "cancelled" and execution.elapsed_seconds < 600
    assert all(_stopped(int(pid)) for pid in pids.read_text(encoding="utf-8").split())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
def test_windows_child_and_its_immediate_descendant_are_born_inside_the_job(tmp_path):
    pids = tmp_path / "pids.txt"
    execution = run_child(_fake("--descendant-pids", str(pids)), cwd=tmp_path, env=os.environ, timeout_seconds=300,
                          grace_seconds=5, reap_seconds=30, capture=Capture(tmp_path / "output.txt"))
    assert execution.containment == "job_object" and execution.returncode == 0
    assert execution.resources is not None and execution.resources.processes >= 2
    assert execution.actions == ("descendants_terminated",)
    assert all(_stopped(int(pid)) for pid in pids.read_text(encoding="utf-8").split())


def test_process_job_reports_deadline_and_cancellation_as_states(tmp_path):
    job = process_job("hang", _fake("--sleep", "600"), cwd=tmp_path, env=os.environ, timeout_seconds=1,
                      grace_seconds=1, capture=Capture(tmp_path / "hang.txt"))
    [result] = run_plan(build_plan([job]), workers=1).results
    assert result.state == "timed_out" and "deadline of 1 s" in result.error


_PAPER_WORKER = """
import os
import subprocess
import sys
import time

processed = 0

def process(payload):
    global processed
    processed += 1
    action = payload.get("action")
    if action == "crash":
        os._exit(7)
    if action == "raise":
        raise ValueError("no such package")
    if action == "exit":
        raise SystemExit(4)
    if action == "print":
        print(payload["text"], flush=True)
    if action == "unserializable":
        return {1, 2}
    if action == "hang":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        with open(payload["pids"], "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\\n{child.pid}\\n")
        time.sleep(600)
    if action == "dirty":
        os.chdir(payload["somewhere"])
        os.environ["PAPER_DIRTY"] = "yes"
        sys.argv.append("dirty")
    return {"pid": os.getpid(), "processed": processed, "cwd": os.getcwd(),
            "dirty": os.environ.get("PAPER_DIRTY"), "argv": len(sys.argv)}
"""


def _spec(tmp_path: Path, **fields) -> WorkerSpec:
    (tmp_path / "paper_worker.py").write_text(_PAPER_WORKER, encoding="utf-8")
    return WorkerSpec(sys.executable, "paper_worker:process", tmp_path, dict(os.environ), tmp_path / "logs",
                      python_path=(str(tmp_path),), **fields)


@pytest.fixture
def pool():
    workers = WorkerPool(max_workers=2)
    yield workers
    workers.close()


def test_worker_serves_many_jobs_so_its_process_and_caches_survive(tmp_path, pool):
    spec = _spec(tmp_path)
    first = pool.run(spec, {}, timeout_seconds=300)
    second = pool.run(spec, {}, timeout_seconds=300)
    assert first.execution.trigger == "exit" and first.reused is False and second.reused is True
    assert first.value["pid"] == second.value["pid"] == first.worker_pid
    assert (first.value["processed"], second.value["processed"]) == (1, 2)
    assert pool.workers_started == 1


def test_jobs_per_worker_recycles_and_one_gives_a_fresh_process_per_job(tmp_path, pool):
    spec = _spec(tmp_path, jobs_per_worker=2)
    pids = [pool.run(spec, {}, timeout_seconds=300).value["pid"] for _ in range(5)]
    assert pids[0] == pids[1] and pids[2] == pids[3] and len({pids[0], pids[2], pids[4]}) == 3
    fresh = _spec(tmp_path, jobs_per_worker=1)
    values = [pool.run(fresh, {}, timeout_seconds=300).value for _ in range(2)]
    assert values[0]["pid"] != values[1]["pid"] and values[1]["processed"] == 1


def test_a_jobs_process_state_does_not_reach_the_next_job(tmp_path, pool):
    spec = _spec(tmp_path)
    (tmp_path / "somewhere").mkdir()
    pool.run(spec, {"action": "dirty", "somewhere": str(tmp_path / "somewhere")}, timeout_seconds=300)
    after = pool.run(spec, {}, timeout_seconds=300).value
    assert after["dirty"] is None and Path(after["cwd"]) == tmp_path and after["processed"] == 2
    assert after["argv"] == pool.run(spec, {}, timeout_seconds=300).value["argv"]


def test_a_crash_loses_only_that_job_and_the_next_gets_a_new_worker(tmp_path, pool):
    spec = _spec(tmp_path)
    first = pool.run(spec, {}, timeout_seconds=300)
    crashed = pool.run(spec, {"action": "crash"}, timeout_seconds=300)
    assert crashed.execution.trigger == "crashed" and crashed.execution.returncode == 7
    assert crashed.error == "worker exited with code 7" and crashed.value is None
    after = pool.run(spec, {}, timeout_seconds=300)
    assert after.value["pid"] != first.value["pid"] and after.reused is False and after.value["processed"] == 1


def test_a_deadline_stops_only_that_job_and_takes_its_descendants(tmp_path, pool, monkeypatch):
    spec = _spec(tmp_path, grace_seconds=0.2)
    pids = tmp_path / "pids.txt"
    monkeypatch.setattr("core.batch_engine.pool.time", _ReadyClock(pids))
    hung = pool.run(spec, {"action": "hang", "pids": str(pids)}, timeout_seconds=1)
    monkeypatch.undo()
    assert hung.execution.trigger == "deadline" and hung.execution.actions and hung.value is None
    assert all(_stopped(int(pid)) for pid in pids.read_text(encoding="utf-8").split())
    assert pool.run(spec, {}, timeout_seconds=300).execution.trigger == "exit"


def test_cancel_stops_a_running_job(tmp_path, pool):
    spec = _spec(tmp_path, grace_seconds=0.2)
    pids = tmp_path / "pids.txt"
    cancel = threading.Event()

    def cancel_when_running():
        assert _wait_for(pids.exists)
        cancel.set()

    watcher = threading.Thread(target=cancel_when_running, daemon=True)
    watcher.start()
    result = pool.run(spec, {"action": "hang", "pids": str(pids)}, timeout_seconds=600, cancel=cancel)
    watcher.join(60)
    assert result.execution.trigger == "cancelled"
    assert all(_stopped(int(pid)) for pid in pids.read_text(encoding="utf-8").split())


@pytest.mark.parametrize("action,message", [
    ("raise", "ValueError: no such package"),
    ("exit", "the job called exit with 4"),
    ("unserializable", "TypeError"),
])
def test_a_jobs_own_error_leaves_its_worker_usable(tmp_path, pool, action, message):
    spec = _spec(tmp_path)
    first = pool.run(spec, {}, timeout_seconds=300)
    failed = pool.run(spec, {"action": action}, timeout_seconds=300)
    assert failed.execution.trigger == "exit" and message in failed.error and failed.value is None
    assert pool.run(spec, {}, timeout_seconds=300).value["pid"] == first.value["pid"]


def test_a_worker_that_cannot_start_reports_why(tmp_path, pool):
    spec = replace(_spec(tmp_path), entry="no_such_module:process")
    result = pool.run(spec, {}, timeout_seconds=300)
    assert result.execution.trigger == "crashed" and "no_such_module" in result.error
    missing = replace(_spec(tmp_path), interpreter=str(tmp_path / "no-python"))
    result = pool.run(missing, {}, timeout_seconds=300)
    assert result.execution.trigger == "crashed" and "could not start a worker" in result.error


def test_each_job_gets_only_its_own_output(tmp_path, pool):
    spec = _spec(tmp_path)
    captures = [Capture(tmp_path / f"job-{n}.txt") for n in range(2)]
    for n, capture in enumerate(captures):
        result = pool.run(spec, {"action": "print", "text": f"paper {n}"}, timeout_seconds=300, capture=capture)
        assert result.execution.capture["stdout"]["retained_bytes"] == captures[n].stdout.stat().st_size
    assert "paper 0" in captures[0].stdout.read_text(encoding="utf-8")
    second = captures[1].stdout.read_text(encoding="utf-8")
    assert "paper 1" in second and "paper 0" not in second


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
def test_a_job_reports_its_own_share_of_the_workers_resources(tmp_path, pool):
    spec = _spec(tmp_path)
    pool.run(spec, {}, timeout_seconds=300)
    result = pool.run(spec, {}, timeout_seconds=300)
    assert result.execution.containment == "job_object" and result.execution.resources.scope == "job_object"
    assert result.execution.resources.processes == 0


def test_workers_for_another_environment_are_retired_to_stay_within_budget(tmp_path):
    (tmp_path / "other").mkdir()
    spec = _spec(tmp_path)
    other = replace(spec, cwd=tmp_path / "other")
    workers = WorkerPool(max_workers=1)
    try:
        first = workers.run(spec, {}, timeout_seconds=300)
        second = workers.run(other, {}, timeout_seconds=300)
        assert first.worker_pid != second.worker_pid and second.reused is False
        assert _wait_for(lambda: _stopped(first.worker_pid))
        assert workers.workers_started == 2
    finally:
        workers.close()
    assert _wait_for(lambda: _stopped(second.worker_pid))


def test_close_stops_idle_workers(tmp_path):
    workers = WorkerPool(max_workers=1)
    pid = workers.run(_spec(tmp_path), {}, timeout_seconds=300).worker_pid
    assert _pid_is_running(pid) is True
    workers.close()
    assert _wait_for(lambda: _stopped(pid))
    workers.close()


def test_pooled_jobs_run_through_the_queue_with_mixed_verdicts_and_one_queue_rule(tmp_path, pool):
    spec = _spec(tmp_path)
    jobs = [pooled_job(name, pool, spec, payload, timeout_seconds=300, estimated_cost=cost)
            for name, payload, cost in (("good", {}, 4), ("crash", {"action": "crash"}, 3), ("raises", {"action": "raise"}, 2),
                                        ("after", {}, 1))]
    batch = run_plan(build_plan(jobs), workers=2)
    assert [result.state for result in batch.results] == ["succeeded", "failed", "failed", "succeeded"]
    assert batch.results[1].error == "worker exited with code 7"
    assert "no such package" in batch.results[2].error
    assert batch.results[3].value.value["pid"]


def test_children_that_overlap_are_marked_so_process_wide_totals_are_not_split():
    first = _enter_child()
    assert first.overlapped is False
    second = _enter_child()
    assert first.overlapped is True and second.overlapped is True
    _leave_child(first)
    _leave_child(second)
    alone = _enter_child()
    assert isinstance(alone, _ChildSlot) and alone.overlapped is False
    _leave_child(alone)
    assert _resource_usage(None, 0, None) is None


def test_process_job_declares_extra_writes_and_plan_rejects_collisions(tmp_path):
    shared_dir = tmp_path / "shared"
    first = process_job(
        "first", _fake("exit", "0"), cwd=tmp_path, env=os.environ,
        timeout_seconds=10.0, writes=(shared_dir,),
    )
    second = process_job(
        "second", _fake("exit", "0"), cwd=tmp_path, env=os.environ,
        timeout_seconds=10.0, writes=(shared_dir / "nested.txt",),
    )
    with pytest.raises(PlanError, match="writes"):
        build_plan([first, second])


def test_run_plan_enforces_batch_deadline_and_cancels_running_and_pending():
    started = threading.Event()
    saw_cancel = threading.Event()

    def slow(context):
        started.set()
        if context.cancel.wait(timeout=5.0):
            saw_cancel.set()
            raise Cancelled("batch deadline")
        return "finished"

    plan = build_plan([_job("slow", slow), _job("queued", slow)])
    batch = run_plan(plan, workers=1, deadline_seconds=0.25)
    assert started.is_set()
    assert saw_cancel.is_set()
    assert batch.stop_reason == "batch_deadline"
    assert batch.cleanup == "confirmed"
    assert batch.results[0].state == "cancelled"
    assert batch.results[1].state == "not_started"
    assert batch.results[1].error == "batch_deadline"


def test_run_plan_validates_deadline_seconds():
    plan = build_plan([_job("ok")])
    for invalid in (0, -1.0, float("inf"), float("nan"), True):
        with pytest.raises(ValueError, match="deadline_seconds"):
            run_plan(plan, workers=1, deadline_seconds=invalid)


def test_run_plan_invokes_on_start_serialized_with_dispatch_index():
    events: list[tuple[str, str, int]] = []
    plan = build_plan([_job("light", estimated_cost=1.0), _job("heavy", estimated_cost=10.0)])
    batch = run_plan(
        plan,
        workers=1,
        on_start=lambda job, idx: events.append(("start", job.id, idx)),
        on_result=lambda res: events.append(("done", res.id, res.dispatch_index or 0)) or None,
    )
    assert batch.summary == {"succeeded": 2}
    assert events == [
        ("start", "heavy", 0),
        ("done", "heavy", 0),
        ("start", "light", 1),
        ("done", "light", 1),
    ]
