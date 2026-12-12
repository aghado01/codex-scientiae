"""Concurrent inventory-tree batch runner built on ``core.batch_engine``."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.batch_engine.batch_queue import BatchResult, JobResult, Stop, run_plan
from core.batch_engine.budget import Budget, resolve_budget
from core.batch_engine.capture import Capture
from core.batch_engine.executor import Execution
from core.batch_engine.plan import Job, build_plan
from core.batch_engine.process import process_job

from .planning import (
    ArticleAssignment,
    discover_articles,
    mint_engine_run_dir,
    plan_assignments,
    resolve_artifact_run_dir,
    validate_engine_name,
)
from .records import (
    file_reference,
    write_experiment,
    write_inventory_batch,
)

EXECUTOR_EVIDENCE_SCHEMA = "codex-scientiae/executor-execution/0.2"
DEFAULT_MAX_CAPTURE_BYTES = 8 * 1024 * 1024
_STATE_MAP = {
    "succeeded": "Succeeded",
    "failed": "Failed",
    "timed_out": "TimedOut",
    "cancelled": "Cancelled",
    "not_started": "NotStarted",
}
_STRIPPED_ENV = ("PYTHONPATH", "PYTHONHOME")

CommandBuilder = Callable[[ArticleAssignment, Mapping[str, str], Mapping[str, Any]], Sequence[str]]


class InventoryRunError(RuntimeError):
    """Inventory batch execution failed an infrastructure or completion/qualification gate."""


@dataclass(frozen=True)
class InventoryRunConfig:
    """Configuration for one finite inventory batch run."""

    repository_root: Path
    engine: str
    worker: Path
    paths: Sequence[str | os.PathLike[str]] = ()
    engine_root: Path | None = None
    source_role: str = "latex-source-tree"
    worker_parameters: Mapping[str, Any] = field(default_factory=dict)
    experiment_specification: Mapping[str, Any] = field(
        default_factory=lambda: {"schema": "codex-scientiae/acquisition/1"}
    )
    run_dir: Path | None = None
    python_executable: str = sys.executable
    command_builder: CommandBuilder | None = None
    max_workers: int | None = None
    reserved_cores: int = 2
    min_items_per_worker: int = 1
    process_timeout_seconds: float = 300.0
    execution_timeout_seconds: float | None = None
    cleanup_timeout_seconds: float = 30.0
    grace_seconds: float = 5.0
    reap_seconds: float = 30.0
    max_capture_bytes: int = DEFAULT_MAX_CAPTURE_BYTES
    require_qualification: bool = False
    fail_on_article_failure: bool = False
    fail_fast: bool = False
    progress: Callable[[str], None] | None = None


@dataclass(frozen=True)
class InventoryRunOutcome:
    """Structured result of a completed inventory batch run."""

    run_dir: Path
    experiment_path: Path
    executor_path: Path
    batch_path: Path
    experiment: dict[str, Any]
    executor: dict[str, Any]
    batch: dict[str, Any]
    budget: Budget
    summary_line: str


def _default_command_builder(python_executable: str, worker: Path) -> CommandBuilder:
    resolved_worker = str(worker.expanduser().resolve())

    def build(
        assignment: ArticleAssignment,
        experiment_ref: Mapping[str, str],
        worker_params: Mapping[str, Any],
    ) -> list[str]:
        return [
            python_executable,
            resolved_worker,
            "--assignment",
            str(assignment.assignment_path),
        ]

    return build


def _worker_environment(
    assignment: ArticleAssignment,
    experiment_ref: Mapping[str, str],
) -> dict[str, str]:
    env = dict(os.environ)
    for key in _STRIPPED_ENV:
        env.pop(key, None)

    temp_str = str(assignment.temp_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["CDXSCI_TEMP"] = temp_str
    env["TEMP"] = temp_str
    env["TMP"] = temp_str
    env["TMPDIR"] = temp_str
    env["CDXSCI_JSON_SCRATCH_ROOT"] = str(assignment.json_scratch_dir)
    env["CDXSCI_BATCH_JOB_ID"] = assignment.job_id
    env["CDXSCI_BATCH_ATTEMPT_ID"] = assignment.attempt_id
    env["CDXSCI_ASSIGNMENT_PATH"] = str(assignment.assignment_path)
    env["CDXSCI_EXPERIMENT_PATH"] = str(experiment_ref["path"])
    env["CDXSCI_EXPERIMENT_SHA256"] = str(experiment_ref["sha256"])
    return env


def _write_assignment_context(
    assignment: ArticleAssignment,
    *,
    engine: str,
    engine_root: Path,
    worker_ref: Mapping[str, str],
    experiment_ref: Mapping[str, str],
    worker_parameters: Mapping[str, Any],
) -> None:
    assignment.job_dir.mkdir(parents=True, exist_ok=True)
    assignment.temp_dir.mkdir(parents=True, exist_ok=True)
    assignment.json_scratch_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "codex-scientiae/worker-assignment/1",
        "engine": engine,
        "engineRoot": str(engine_root),
        "jobId": assignment.job_id,
        "attemptId": assignment.attempt_id,
        "outDirectory": str(assignment.job_dir),
        "tempDirectory": str(assignment.temp_dir),
        "jsonScratchDirectory": str(assignment.json_scratch_dir),
        "recordPath": str(assignment.record_path),
        "article": assignment.article_identity(),
        "experiment": dict(experiment_ref),
        "worker": dict(worker_ref),
        "workerParameters": dict(worker_parameters),
    }
    assignment.assignment_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _format_executor_evidence(
    batch_result: BatchResult,
    *,
    budget: Budget,
) -> dict[str, Any]:
    cleanup_state = "Confirmed" if batch_result.cleanup == "confirmed" else "Incomplete"
    batch_errors: list[str] = []
    if batch_result.stop_reason is not None:
        batch_errors.append(f"batch stopped: {batch_result.stop_reason}")

    rows: list[dict[str, Any]] = []
    for item in batch_result.results:
        execution = item.value if isinstance(item.value, Execution) else None
        errors = [item.error] if item.error else []
        rows.append(
            {
                "id": item.id,
                "index": item.index,
                "dispatchIndex": item.dispatch_index,
                "state": _STATE_MAP.get(item.state, item.state),
                "exitCode": execution.returncode if execution is not None else None,
                "elapsedSeconds": round(item.elapsed_seconds, 4) if item.elapsed_seconds is not None else None,
                "trigger": execution.trigger if execution is not None else None,
                "containment": execution.containment if execution is not None else None,
                "resources": (
                    execution.resources.fields(execution.elapsed_seconds)
                    if execution is not None and execution.resources is not None
                    else None
                ),
                "capture": dict(execution.capture) if execution is not None and execution.capture is not None else None,
                "errors": errors,
            }
        )

    summary = {_STATE_MAP.get(state, state): count for state, count in batch_result.summary.items()}
    return {
        "schema": EXECUTOR_EVIDENCE_SCHEMA,
        "summary": summary,
        "cleanup": {"State": cleanup_state},
        "budget": {
            "workers": budget.workers,
            "policy": budget.policy,
            "logicalCores": budget.logical_cores,
            "reservedCores": budget.reserved_cores,
            "itemCount": budget.item_count,
        },
        "elapsedSeconds": round(batch_result.elapsed_seconds, 4),
        "stopReason": batch_result.stop_reason,
        "errors": batch_errors,
        "warnings": list(budget.warnings),
        "results": rows,
    }


def run_inventory_batch(
    config: InventoryRunConfig,
    *,
    cancel: threading.Event | None = None,
) -> InventoryRunOutcome:
    """Plan, freeze, execute concurrently via ``core.batch_engine``, and publish verified batch evidence."""
    started_utc = datetime.now(timezone.utc)
    validate_engine_name(config.engine)

    repo_root = config.repository_root.expanduser().resolve()
    worker_path = config.worker.expanduser().resolve()
    if not worker_path.is_file():
        raise InventoryRunError(f"worker entrypoint not found: {worker_path}")
    engine_root = (config.engine_root or worker_path.parent).expanduser().resolve()
    if not engine_root.is_dir():
        raise InventoryRunError(f"engine_root directory not found: {engine_root}")

    selected_paths = tuple(config.paths) if config.paths else (repo_root / "supellex-private" / "gauntlet",)
    articles = discover_articles(
        selected_paths,
        repository_root=repo_root,
        source_role=config.source_role,
    )

    if config.run_dir is None:
        run_dir = mint_engine_run_dir(repo_root, config.engine)
    else:
        run_dir = resolve_artifact_run_dir(config.run_dir, repository_root=repo_root)
        run_dir.mkdir(parents=True, exist_ok=True)

    assignments = plan_assignments(articles, engine=config.engine, run_dir=run_dir)
    budget = resolve_budget(
        len(assignments),
        max_workers=config.max_workers,
        reserved_cores=config.reserved_cores,
        min_items_per_worker=config.min_items_per_worker,
    )

    policy: dict[str, Any] = {
        "requireQualification": bool(config.require_qualification),
        "maxWorkers": config.max_workers,
        "resolvedWorkers": budget.workers,
        "reservedCores": config.reserved_cores,
        "processTimeoutSeconds": config.process_timeout_seconds,
        "executionTimeoutSeconds": config.execution_timeout_seconds,
        "cleanupTimeoutSeconds": config.cleanup_timeout_seconds,
    }
    experiment, experiment_ref = write_experiment(
        run_dir=run_dir,
        engine=config.engine,
        worker=worker_path,
        assignments=assignments,
        worker_parameters=config.worker_parameters,
        specification=config.experiment_specification,
        policy=policy,
        selected_paths=[str(p) for p in selected_paths],
    )
    worker_ref = file_reference(worker_path)

    builder = config.command_builder or _default_command_builder(config.python_executable, worker_path)
    jobs: list[Job] = []
    for assignment in assignments:
        _write_assignment_context(
            assignment,
            engine=config.engine,
            engine_root=engine_root,
            worker_ref=worker_ref,
            experiment_ref=experiment_ref,
            worker_parameters=config.worker_parameters,
        )
        command = list(builder(assignment, experiment_ref, config.worker_parameters))
        capture = Capture(
            stdout=assignment.stdout_path,
            stderr=assignment.stderr_path,
            limit_bytes=config.max_capture_bytes,
        )
        jobs.append(
            process_job(
                assignment.job_id,
                command,
                cwd=engine_root,
                env=_worker_environment(assignment, experiment_ref),
                timeout_seconds=config.process_timeout_seconds,
                capture=capture,
                grace_seconds=config.grace_seconds,
                reap_seconds=config.reap_seconds,
                estimated_cost=assignment.article.cost_hint,
                writes=(assignment.job_dir, assignment.temp_dir),
                metadata={
                    "slug": assignment.article.slug,
                    "attemptId": assignment.attempt_id,
                    "recordPath": assignment.record_rel_path,
                },
            )
        )

    plan = build_plan(jobs)

    def _on_start(job: Job, dispatch_index: int) -> None:
        if config.progress is not None:
            slug = job.metadata.get("slug", job.id)
            config.progress(f"[{dispatch_index + 1}/{len(assignments)}] start {slug}")

    def _on_result(result: JobResult) -> Stop | None:
        if config.progress is not None:
            elapsed = f"{result.elapsed_seconds:.2f}s" if result.elapsed_seconds is not None else "?"
            config.progress(f"done {result.id}: {result.state} ({elapsed})")
        if config.fail_fast and result.state != "succeeded":
            return Stop("fail_fast", cancel_running=False)
        return None

    batch_result = run_plan(
        plan,
        workers=budget.workers,
        on_start=_on_start,
        on_result=_on_result,
        cancel=cancel,
        cleanup_seconds=config.cleanup_timeout_seconds,
        deadline_seconds=config.execution_timeout_seconds,
    )

    executor_evidence = _format_executor_evidence(batch_result, budget=budget)
    executor_path = run_dir / "executor-execution.json"
    executor_path.write_text(
        json.dumps(executor_evidence, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    batch_record, _ = write_inventory_batch(
        run_dir=run_dir,
        executor_evidence=executor_evidence,
        started_utc=started_utc,
    )

    cov = batch_record["coverage"]
    summary_line = (
        f"Inventory batch: engine={config.engine}; articles={cov['expected']}; "
        f"ok={cov['complete']}; failed={cov['failed']}; missing={cov['missing']}; "
        f"invalid={cov['invalid']}; workers={budget.workers}; batch={run_dir}"
    )
    outcome = InventoryRunOutcome(
        run_dir=run_dir,
        experiment_path=run_dir / "experiment.json",
        executor_path=executor_path,
        batch_path=run_dir / "batch.json",
        experiment=experiment,
        executor=executor_evidence,
        batch=batch_record,
        budget=budget,
        summary_line=summary_line,
    )

    if executor_evidence["errors"] or executor_evidence["cleanup"]["State"] != "Confirmed":
        raise InventoryRunError(
            f"Inventory batch executor reported infrastructure errors; see '{outcome.batch_path}'"
        )
    if config.fail_on_article_failure and (
        batch_record["status"] != "complete"
        or (config.require_qualification and batch_record["qualification"]["status"] != "pass")
    ):
        raise InventoryRunError(
            f"Inventory batch gate failed: status={batch_record['status']}; "
            f"qualification={batch_record['qualification']['status']}; see '{outcome.batch_path}'"
        )
    return outcome
