"""Schema-validated, hash-pinned reader/writer for inventory-experiment/1, paper-run/1, and inventory-batch/1."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema
from filelock import FileLock

from .planning import ArticleAssignment

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "inventory-records" / "inventory-records.schema.json"
EXPERIMENT_SCHEMA = "codex-scientiae/inventory-experiment/1"
PAPER_SCHEMA = "codex-scientiae/paper-run/1"
BATCH_SCHEMA = "codex-scientiae/inventory-batch/1"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class InventoryRecordError(ValueError):
    """An inventory record failed schema validation, path confinement, or integrity verification."""


@dataclass(frozen=True)
class VerifiedPaper:
    """One verified paper-run record read back from a batch."""

    record: dict[str, Any]
    reference: dict[str, str]
    directory: Path


@dataclass(frozen=True)
class VerifiedBatch:
    """Validated batch record, its frozen experiment plan, and all verified paper runs."""

    record: dict[str, Any]
    plan: dict[str, Any]
    reference: dict[str, str]
    papers: tuple[VerifiedPaper, ...]


@lru_cache(maxsize=1)
def _validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sha256_file(path: Path) -> tuple[str, int]:
    """Return ``(lowercase_sha256_hex, byte_length)`` for ``path``."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def file_reference(path: Path) -> dict[str, str]:
    """Return ``{"path": absolute_path, "sha256": hex64}`` matching ``inventory-records.schema.json``."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise InventoryRecordError(f"referenced file does not exist: {resolved}")
    digest, _ = sha256_file(resolved)
    return {"path": str(resolved), "sha256": digest}


def artifact_reference(root: Path, relative_path: str) -> dict[str, Any]:
    """Compute a schema-compliant artifact entry ``{"path", "sha256", "bytes"}`` under ``root``."""
    resolved = resolve_record_path(root, relative_path)
    if not resolved.is_file():
        raise InventoryRecordError(f"artifact file does not exist: {resolved}")
    digest, size = sha256_file(resolved)
    return {"path": relative_path, "sha256": digest, "bytes": size}


def resolve_record_path(root: Path, relative: str) -> Path:
    """Resolve a forward-slash relative path inside ``root``, rejecting traversal and reparse points."""
    if (
        not isinstance(relative, str)
        or not relative
        or "\\" in relative
        or ":" in relative
        or relative.startswith("/")
        or any(part in ("", ".", "..") for part in relative.split("/"))
    ):
        raise InventoryRecordError(f"invalid record-relative path: {relative!r}")

    resolved_root = root.expanduser().resolve()
    parts = relative.split("/")
    candidate = resolved_root.joinpath(*parts)
    try:
        candidate.resolve(strict=False).relative_to(resolved_root)
    except ValueError as error:
        raise InventoryRecordError(f"record path escapes its owner: {relative!r}") from error

    cursor = resolved_root
    for part in parts:
        cursor = cursor / part
        if cursor.exists() or cursor.is_symlink():
            info = os.lstat(cursor)
            if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
                raise InventoryRecordError(f"reparse point or symlink in record path: {relative!r}")
    return candidate


def verify_file_reference(reference: Mapping[str, Any], *, root: Path | None = None) -> Path:
    """Verify a ``reference`` or ``artifact`` object's SHA-256 and optional byte length."""
    raw_path = reference.get("path")
    expected_hash = reference.get("sha256")
    if not isinstance(raw_path, str) or not isinstance(expected_hash, str):
        raise InventoryRecordError("malformed file reference")
    target = resolve_record_path(root, raw_path) if root is not None else Path(raw_path).expanduser().resolve()
    if not target.is_file():
        raise InventoryRecordError(f"missing referenced file: {target}")
    actual_hash, actual_bytes = sha256_file(target)
    if actual_hash != expected_hash:
        raise InventoryRecordError(f"changed artifact: {target}")
    if "bytes" in reference and actual_bytes != reference["bytes"]:
        raise InventoryRecordError(f"artifact length mismatch: {target}")
    return target


def validate_inventory_record(record: Mapping[str, Any]) -> None:
    """Validate an experiment, paper-run, or batch dict against ``inventory-records.schema.json``."""
    errors = sorted(_validator().iter_errors(record), key=lambda err: list(err.path))
    if errors:
        first = errors[0]
        location = ".".join(str(p) for p in first.path) or "<root>"
        raise InventoryRecordError(f"invalid inventory record at {location}: {first.message}")

    if record.get("schema") == PAPER_SCHEMA:
        is_running = record.get("status") == "running"
        ended_is_none = record.get("endedUtc") is None
        if is_running != ended_is_none:
            raise InventoryRecordError("paper terminal status and endedUtc disagree")
        qual = record.get("qualification", {})
        if qual.get("status") == "pass" and (record.get("status") != "complete" or qual.get("issues")):
            raise InventoryRecordError("invalid passing qualification")


def _assert_experiment_assignments(plan: Mapping[str, Any]) -> None:
    validate_inventory_record(plan)
    if plan.get("schema") != EXPERIMENT_SCHEMA:
        raise InventoryRecordError(f"expected {EXPERIMENT_SCHEMA}, got {plan.get('schema')!r}")
    for field_name in ("jobId", "attemptId", "record"):
        seen: set[str] = set()
        for assignment in plan["assignments"]:
            key = str(assignment[field_name]).casefold()
            if key in seen:
                raise InventoryRecordError(f"duplicate experiment {field_name}: {assignment[field_name]}")
            seen.add(key)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise InventoryRecordError(f"cannot read JSON record {path}: {error}") from error
    if not isinstance(loaded, dict):
        raise InventoryRecordError(f"record is not a JSON object: {path}")
    return loaded


def _write_record_atomic(path: Path, record: Mapping[str, Any], *, paper: bool = False) -> None:
    validate_inventory_record(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(f"{path}.lock")
    tmp_path = Path(f"{path}.{uuid.uuid4().hex}.tmp")

    with FileLock(str(lock_path)):
        try:
            if path.exists():
                if not paper:
                    raise InventoryRecordError(f"terminal record already exists: {path}")
                existing = _read_json(path)
                validate_inventory_record(existing)
                if (
                    existing.get("status") != "running"
                    or existing.get("attemptId") != record.get("attemptId")
                    or existing.get("experiment", {}).get("sha256") != record.get("experiment", {}).get("sha256")
                ):
                    raise InventoryRecordError(f"terminal or foreign paper record already exists: {path}")

            payload = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def write_experiment(
    *,
    run_dir: Path,
    engine: str,
    worker: Path,
    assignments: Sequence[ArticleAssignment],
    worker_parameters: Mapping[str, Any] | None = None,
    specification: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    selected_paths: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, str]]:
    """Freeze planned assignments, worker hash, and policy into ``<run_dir>/experiment.json``."""
    if not assignments:
        raise InventoryRecordError("cannot write experiment with zero assignments")

    effective_policy = {"requireQualification": False, **(dict(policy) if policy else {})}
    effective_spec = dict(specification) if specification else {"schema": "codex-scientiae/acquisition/1"}
    implementation_refs = [
        file_reference(Path(__file__).resolve()),
        file_reference(SCHEMA_PATH),
    ]
    plan: dict[str, Any] = {
        "schema": EXPERIMENT_SCHEMA,
        "engine": engine,
        "createdUtc": utc_now_iso(),
        "worker": file_reference(worker),
        "implementation": implementation_refs,
        "workerParameters": dict(worker_parameters or {}),
        "selectedPaths": list(selected_paths) if selected_paths else [str(a.article.article_dir) for a in assignments],
        "policy": effective_policy,
        "specification": effective_spec,
        "assignments": [assignment.assignment_record() for assignment in assignments],
    }
    _assert_experiment_assignments(plan)
    exp_path = run_dir / "experiment.json"
    _write_record_atomic(exp_path, plan, paper=False)
    return plan, file_reference(exp_path)


def read_paper_run(
    path: Path,
    assignment: Mapping[str, Any],
    experiment_ref: Mapping[str, Any],
    *,
    metadata_only: bool = False,
) -> VerifiedPaper:
    """Validate one worker ``run.json`` against its assignment, experiment hash, and artifact bytes."""
    record = _read_json(path)
    validate_inventory_record(record)
    run_dir = Path(str(experiment_ref["path"])).parent
    expected_path = resolve_record_path(run_dir, str(assignment["record"]))
    if path.resolve() != expected_path.resolve():
        raise InventoryRecordError("worker record is outside its assigned address")

    if (
        record.get("schema") != PAPER_SCHEMA
        or record.get("jobId") != assignment["jobId"]
        or record.get("attemptId") != assignment["attemptId"]
        or record.get("experiment", {}).get("path") != experiment_ref["path"]
        or record.get("experiment", {}).get("sha256") != experiment_ref["sha256"]
    ):
        raise InventoryRecordError("wrong paper assignment or experiment")

    for key, expected_val in assignment["article"].items():
        if record["article"].get(key) != expected_val:
            raise InventoryRecordError(f"wrong paper identity: {key}")

    seen: set[str] = set()
    for artifact in record["artifacts"]:
        rel = str(artifact["path"])
        if rel.casefold() in seen:
            raise InventoryRecordError(f"duplicate paper artifact: {rel}")
        seen.add(rel.casefold())
        resolve_record_path(path.parent, rel)
        if not metadata_only and record["status"] != "running":
            verify_file_reference(artifact, root=path.parent)

    return VerifiedPaper(record=record, reference=file_reference(path), directory=path.parent)


def write_paper_run(out_dir: Path, record: Mapping[str, Any]) -> dict[str, str]:
    """Worker-side publication helper for ``<out_dir>/run.json`` with full assignment & artifact checks."""
    validate_inventory_record(record)
    if record.get("schema") != PAPER_SCHEMA:
        raise InventoryRecordError(f"expected {PAPER_SCHEMA}")

    exp_ref = record["experiment"]
    verify_file_reference(exp_ref)
    plan = _read_json(Path(str(exp_ref["path"])))
    _assert_experiment_assignments(plan)
    for ref in (plan["worker"], *plan["implementation"]):
        verify_file_reference(ref)

    matches = [
        a for a in plan["assignments"]
        if a["jobId"] == record["jobId"] and a["attemptId"] == record["attemptId"]
    ]
    if len(matches) != 1:
        raise InventoryRecordError("unknown or duplicate paper assignment")
    assignment = matches[0]

    run_dir = Path(str(exp_ref["path"])).parent
    expected = resolve_record_path(run_dir, str(assignment["record"]))
    target = (out_dir.expanduser().resolve() / "run.json")
    if target != expected.resolve():
        raise InventoryRecordError("worker attempted publication outside its assigned record")

    for key, expected_val in assignment["article"].items():
        if record["article"].get(key) != expected_val:
            raise InventoryRecordError(f"wrong paper identity: {key}")

    producer = record["producer"]
    if (
        producer["engine"] != plan["engine"]
        or producer["worker"]["path"] != plan["worker"]["path"]
        or producer["worker"]["sha256"] != plan["worker"]["sha256"]
    ):
        raise InventoryRecordError("wrong paper producer")

    seen: set[str] = set()
    for artifact in record["artifacts"]:
        rel = str(artifact["path"])
        if rel.casefold() in seen:
            raise InventoryRecordError(f"duplicate paper artifact: {rel}")
        seen.add(rel.casefold())
        if rel in ("run.json", "run.json.lock"):
            raise InventoryRecordError("a paper record cannot hash itself")
        verify_file_reference(artifact, root=out_dir)

    _write_record_atomic(target, record, paper=True)
    return file_reference(target)


def write_inventory_batch(
    *,
    run_dir: Path,
    executor_evidence: Mapping[str, Any],
    started_utc: datetime,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Aggregate worker ``run.json`` files and ``executor-execution.json`` into ``batch.json``."""
    resolved_run = run_dir.expanduser().resolve()
    experiment_ref = file_reference(resolved_run / "experiment.json")
    plan = _read_json(Path(experiment_ref["path"]))
    _assert_experiment_assignments(plan)

    issues: list[str] = []
    for ref in (plan["worker"], *plan["implementation"]):
        try:
            verify_file_reference(ref)
        except InventoryRecordError as error:
            issues.append(str(error))

    exec_results: Sequence[Mapping[str, Any]] = executor_evidence.get("results", ())
    coverage: dict[str, int] = {
        "expected": len(plan["assignments"]),
        "complete": 0,
        "failed": 0,
        "nonterminal": 0,
        "missing": 0,
        "invalid": 0,
        "unexpected": 0,
    }
    rows: list[dict[str, Any]] = []
    totals: dict[str, float] = {}
    qualifications: list[str] = []
    expected_paths: set[str] = set()

    for assignment in plan["assignments"]:
        record_path = resolve_record_path(resolved_run, str(assignment["record"]))
        expected_paths.add(os.path.normcase(str(record_path.resolve())))
        matches = [r for r in exec_results if r.get("id") == assignment["jobId"]]

        row_issues: list[str] = []
        executor_obs: dict[str, Any] | None = None
        if len(matches) == 1:
            res = matches[0]
            executor_obs = {
                "state": str(res.get("state", "")),
                "exitCode": res.get("exitCode"),
                "errors": list(res.get("errors", ())),
            }
        else:
            row_issues.append("Missing or duplicate executor result")

        row_sha: str | None = None
        row_state = "missing"
        row_summary: dict[str, float] = {}

        if record_path.is_file():
            row_sha = file_reference(record_path)["sha256"]
            try:
                verified = read_paper_run(record_path, assignment, experiment_ref)
                rec = verified.record
                if (
                    rec["producer"]["engine"] != plan["engine"]
                    or rec["producer"]["worker"]["path"] != plan["worker"]["path"]
                    or rec["producer"]["worker"]["sha256"] != plan["worker"]["sha256"]
                ):
                    raise InventoryRecordError("wrong paper producer")
                row_state = "nonterminal" if rec["status"] == "running" else str(rec["status"])
                if row_state in ("complete", "failed"):
                    row_summary = dict(rec["summary"])
                    for key, value in rec["summary"].items():
                        totals[key] = totals.get(key, 0.0) + float(value)
                qualifications.append(str(rec["qualification"]["status"]))
            except InventoryRecordError as error:
                row_state = "invalid"
                row_issues.append(str(error))

        if row_state == "complete" and (
            len(matches) != 1
            or str(matches[0].get("state")) != "Succeeded"
            or matches[0].get("exitCode") not in (0, None)
        ):
            row_issues.append("Complete worker record disagrees with executor outcome")

        coverage[row_state] += 1
        for item_issue in row_issues:
            issues.append(f"{assignment['jobId']}: {item_issue}")

        rows.append(
            {
                "jobId": assignment["jobId"],
                "attemptId": assignment["attemptId"],
                "path": assignment["record"],
                "sha256": row_sha,
                "state": row_state,
                "executor": executor_obs,
                "issues": row_issues,
                "summary": row_summary,
            }
        )

    jobs_root = resolved_run / "jobs"
    if jobs_root.is_dir():
        for found in sorted(jobs_root.rglob("run.json")):
            if found.is_file() and os.path.normcase(str(found.resolve())) not in expected_paths:
                coverage["unexpected"] += 1
                issues.append(f"Unexpected worker record: {found}")

    planned_ids = {str(a["jobId"]) for a in plan["assignments"]}
    for res in exec_results:
        if str(res.get("id")) not in planned_ids:
            issues.append(f"Unexpected executor result: {res.get('id')}")

    for err in executor_evidence.get("errors", ()):
        issues.append(str(err))

    cleanup = executor_evidence.get("cleanup")
    if not isinstance(cleanup, Mapping) or cleanup.get("State") != "Confirmed":
        issues.append("Executor cleanup is not confirmed")

    complete = coverage["complete"] == coverage["expected"] and len(issues) == 0
    if not complete:
        qual_status = "incomplete"
    elif not plan["policy"].get("requireQualification", False):
        qual_status = "not-requested"
    elif any(q != "pass" for q in qualifications):
        qual_status = "fail"
    else:
        qual_status = "pass"

    ended_utc = datetime.now(timezone.utc)
    duration_ms = max(0.0, (ended_utc - started_utc).total_seconds() * 1000.0)
    batch: dict[str, Any] = {
        "schema": BATCH_SCHEMA,
        "engine": plan["engine"],
        "experiment": experiment_ref,
        "executor": file_reference(resolved_run / "executor-execution.json"),
        "startedUtc": started_utc.isoformat().replace("+00:00", "Z"),
        "endedUtc": ended_utc.isoformat().replace("+00:00", "Z"),
        "durationMs": round(duration_ms, 3),
        "status": "complete" if complete else "incomplete",
        "coverage": coverage,
        "records": rows,
        "totals": totals,
        "issues": issues,
        "qualification": {"status": qual_status, "issues": list(issues)},
    }
    batch_path = resolved_run / "batch.json"
    _write_record_atomic(batch_path, batch, paper=False)
    return batch, file_reference(batch_path)


def read_inventory_batch(run_dir: Path) -> VerifiedBatch:
    """Read and cryptographically verify ``batch.json``, ``experiment.json``, ``executor-execution.json``, and all worker records."""
    resolved_run = run_dir.expanduser().resolve()
    batch_path = resolved_run / "batch.json"
    batch = _read_json(batch_path)
    validate_inventory_record(batch)
    if batch.get("schema") != BATCH_SCHEMA:
        raise InventoryRecordError(f"expected {BATCH_SCHEMA}")

    exp_path = verify_file_reference(batch["experiment"])
    exec_path = verify_file_reference(batch["executor"])
    if exp_path != (resolved_run / "experiment.json").resolve() or exec_path != (resolved_run / "executor-execution.json").resolve():
        raise InventoryRecordError("batch references another run")

    plan = _read_json(exp_path)
    _assert_experiment_assignments(plan)
    if batch["engine"] != plan["engine"]:
        raise InventoryRecordError("batch engine mismatch")

    execution = _read_json(exec_path)
    if len(batch["records"]) != len(plan["assignments"]) or batch["coverage"]["expected"] != len(plan["assignments"]):
        raise InventoryRecordError("batch coverage mismatch")

    verified_papers: list[VerifiedPaper] = []
    coverage = {"complete": 0, "failed": 0, "nonterminal": 0, "missing": 0, "invalid": 0}
    totals: dict[str, float] = {}
    qualifications: list[str] = []
    exec_results = execution.get("results", [])
    executor_complete = (
        execution.get("cleanup", {}).get("State") == "Confirmed"
        and len(execution.get("errors", [])) == 0
        and len(exec_results) == len(plan["assignments"])
    )

    for assignment in plan["assignments"]:
        matches = [
            r for r in batch["records"]
            if r["jobId"] == assignment["jobId"]
            and r["attemptId"] == assignment["attemptId"]
            and r["path"] == assignment["record"]
        ]
        if len(matches) != 1:
            raise InventoryRecordError(f"missing or duplicate batch reference: {assignment['jobId']}")
        row = matches[0]
        coverage[row["state"]] += 1

        outcomes = [o for o in exec_results if o.get("id") == assignment["jobId"]]
        if len(outcomes) == 1:
            outcome = outcomes[0]
            obs = row["executor"]
            if (
                obs is None
                or obs.get("state") != outcome.get("state")
                or obs.get("exitCode") != outcome.get("exitCode")
                or list(obs.get("errors", ())) != list(outcome.get("errors", ()))
            ):
                raise InventoryRecordError(f"batch executor observation mismatch: {assignment['jobId']}")
            if outcome.get("state") != "Succeeded" or outcome.get("exitCode") not in (0, None) or outcome.get("errors"):
                executor_complete = False
        else:
            executor_complete = False
            if row["executor"] is not None:
                raise InventoryRecordError(f"batch invents an executor observation: {assignment['jobId']}")

        if row["state"] not in ("complete", "failed"):
            continue

        record_path = resolve_record_path(resolved_run, str(row["path"]))
        verify_file_reference({"path": str(record_path), "sha256": row["sha256"]})
        paper = read_paper_run(record_path, assignment, batch["experiment"])
        if paper.record["status"] != row["state"]:
            raise InventoryRecordError("batch worker state mismatch")
        if (
            paper.record["producer"]["engine"] != plan["engine"]
            or paper.record["producer"]["worker"]["path"] != plan["worker"]["path"]
            or paper.record["producer"]["worker"]["sha256"] != plan["worker"]["sha256"]
        ):
            raise InventoryRecordError("wrong paper producer")
        if row["summary"] != paper.record["summary"]:
            raise InventoryRecordError("batch worker summary mismatch")
        for key, value in paper.record["summary"].items():
            totals[key] = totals.get(key, 0.0) + float(value)
        qualifications.append(str(paper.record["qualification"]["status"]))
        verified_papers.append(paper)

    for key, count in coverage.items():
        if batch["coverage"][key] != count:
            raise InventoryRecordError(f"batch coverage mismatch on {key}")

    expected_paths = {
        os.path.normcase(str(resolve_record_path(resolved_run, str(a["record"])).resolve()))
        for a in plan["assignments"]
    }
    jobs_root = resolved_run / "jobs"
    unexpected = (
        sum(
            1 for f in jobs_root.rglob("run.json")
            if f.is_file() and os.path.normcase(str(f.resolve())) not in expected_paths
        )
        if jobs_root.is_dir() else 0
    )
    if batch["coverage"]["unexpected"] != unexpected:
        raise InventoryRecordError("batch unexpected-record coverage mismatch")
    if totals != batch["totals"]:
        raise InventoryRecordError("batch totals mismatch")

    if batch["status"] == "complete" and (
        not executor_complete
        or coverage["complete"] != len(plan["assignments"])
        or unexpected != 0
        or batch["issues"]
        or any(r["issues"] for r in batch["records"])
    ):
        raise InventoryRecordError("batch falsely claims completion")

    expected_qual = (
        "incomplete"
        if batch["status"] != "complete"
        else "not-requested"
        if not plan["policy"].get("requireQualification", False)
        else "fail"
        if any(q != "pass" for q in qualifications)
        else "pass"
    )
    if batch["qualification"]["status"] != expected_qual:
        raise InventoryRecordError("batch qualification mismatch")

    return VerifiedBatch(
        record=batch,
        plan=plan,
        reference=file_reference(batch_path),
        papers=tuple(verified_papers),
    )
