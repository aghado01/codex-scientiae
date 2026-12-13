"""Pure planning and article discovery for inventory-tree engine batches."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jsonl_engine.reader import JsonlStore

ENGINE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SAFE_LEAF_RE = re.compile(r"[^A-Za-z0-9._-]+")
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class InventoryPlanError(ValueError):
    """Inventory discovery or batch planning rejected an input or path."""


@dataclass(frozen=True)
class DiscoveredArticle:
    """One deposited article resolved from ``inventory.jsonl`` or ``article.json``."""

    slug: str
    article_dir: Path
    repository_relative_path: str
    source_tree: Path
    tree_sha256: str
    entrypoint: str
    cost_hint: float
    source_role: str
    manifest_source: str


@dataclass(frozen=True)
class ArticleAssignment:
    """Deterministic job, attempt, and output addresses for one article in a run."""

    job_id: str
    attempt_id: str
    address_leaf: str
    article: DiscoveredArticle
    run_dir: Path
    job_dir: Path
    temp_dir: Path
    json_scratch_dir: Path
    record_rel_path: str
    record_path: Path
    stdout_path: Path
    stderr_path: Path
    assignment_path: Path

    def article_identity(self) -> dict[str, str]:
        """Return the ``article`` object matching ``inventory-records.schema.json``."""
        return {
            "slug": self.article.slug,
            "directory": str(self.article.article_dir),
            "repositoryRelativePath": self.article.repository_relative_path,
            "sourceTree": str(self.article.source_tree),
            "treeSha256": self.article.tree_sha256,
            "entrypoint": self.article.entrypoint,
        }

    def assignment_record(self) -> dict[str, Any]:
        """Return the ``assignment`` entry for ``experiment.json``."""
        return {
            "jobId": self.job_id,
            "attemptId": self.attempt_id,
            "article": self.article_identity(),
            "record": self.record_rel_path,
        }


def validate_engine_name(engine: str) -> str:
    if not isinstance(engine, str) or ENGINE_NAME_RE.fullmatch(engine) is None:
        raise InventoryPlanError(
            f"engine name must match {ENGINE_NAME_RE.pattern}: {engine!r}"
        )
    return engine


def _assert_no_reparse_in_descendant(path: Path, root: Path) -> None:
    resolved_root = root.resolve()
    candidate = Path(os.path.abspath(path))
    try:
        rel = candidate.relative_to(resolved_root)
    except ValueError as error:
        raise InventoryPlanError(f"path escapes repository root {resolved_root}: {path}") from error

    cursor = resolved_root
    for part in rel.parts:
        cursor = cursor / part
        if cursor.exists() or cursor.is_symlink():
            info = os.lstat(cursor)
            if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
                raise InventoryPlanError(f"symlink or reparse point is not allowed: {cursor}")


def _sha256_hex(text: str, length: int = 64) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _safe_address_leaf(slug: str, digest: str) -> str:
    cleaned = _SAFE_LEAF_RE.sub("-", slug).strip(".-") or "article"
    return f"{cleaned[:48]}-{digest}"


def _pick_source_form(
    record: Mapping[str, Any], *, source_role: str, label: str,
) -> tuple[Mapping[str, Any], str]:
    forms = record.get("source_forms")
    if not isinstance(forms, list) or not forms:
        raise InventoryPlanError(f"{label}: article manifest has no source_forms")

    if source_role == "any":
        preferred = ("latex-source-tree", "pdf-source", "html-source")
        for role in preferred:
            for form in forms:
                if isinstance(form, Mapping) and form.get("role") == role:
                    return form, role
        first = forms[0]
        if isinstance(first, Mapping) and isinstance(first.get("role"), str):
            return first, first["role"]
        raise InventoryPlanError(f"{label}: malformed source_forms")

    matches = [f for f in forms if isinstance(f, Mapping) and f.get("role") == source_role]
    if not matches:
        raise InventoryPlanError(f"{label}: no source_form with role {source_role!r}")
    return matches[0], source_role


def _article_from_record(
    record: Mapping[str, Any],
    *,
    base_dir: Path,
    from_inventory: bool,
    repository_root: Path,
    source_role: str,
    manifest_source: str,
) -> DiscoveredArticle:
    slug = record.get("slug")
    if not isinstance(slug, str) or not slug.strip():
        raise InventoryPlanError(f"{manifest_source}: article record missing slug")

    form, resolved_role = _pick_source_form(record, source_role=source_role, label=f"{manifest_source}:{slug}")
    form_path = form.get("path")
    sha256 = form.get("sha256")
    if not isinstance(form_path, str) or not form_path.strip():
        raise InventoryPlanError(f"{manifest_source}:{slug}: source_form missing path")
    if not isinstance(sha256, str) or len(sha256) != 64:
        raise InventoryPlanError(f"{manifest_source}:{slug}: source_form missing 64-hex sha256")

    rel_form = Path(*form_path.replace("\\", "/").split("/"))
    if rel_form.is_absolute() or ".." in rel_form.parts:
        raise InventoryPlanError(f"{manifest_source}:{slug}: unsafe source_form path {form_path!r}")

    if from_inventory:
        source_path = (base_dir / rel_form).resolve()
        raw_address = record.get("address")
        if isinstance(raw_address, str) and raw_address.strip():
            rel_addr = Path(*raw_address.replace("\\", "/").split("/"))
            if rel_addr.is_absolute() or ".." in rel_addr.parts:
                raise InventoryPlanError(
                    f"{manifest_source}:{slug}: unsafe inventory address {raw_address!r}"
                )
            addr_path = (base_dir / rel_addr).resolve()
            article_dir = addr_path if addr_path.is_dir() else source_path.parent
        else:
            article_dir = source_path.parent
    else:
        article_dir = base_dir.resolve()
        source_path = (article_dir / rel_form).resolve()

    _assert_no_reparse_in_descendant(article_dir, repository_root)
    if source_path.exists():
        _assert_no_reparse_in_descendant(source_path, repository_root)

    entrypoint = form.get("entrypoint")
    if not isinstance(entrypoint, str) or not entrypoint.strip():
        entrypoint = rel_form.name

    files_count = form.get("files")
    bytes_size = form.get("bytes")
    if isinstance(files_count, (int, float)) and not isinstance(files_count, bool) and files_count > 0:
        cost_hint = float(files_count)
    elif isinstance(bytes_size, (int, float)) and not isinstance(bytes_size, bool) and bytes_size > 0:
        cost_hint = max(1.0, round(float(bytes_size) / 1024.0, 2))
    else:
        cost_hint = 1.0

    rel_article = article_dir.relative_to(repository_root.resolve()).as_posix()
    return DiscoveredArticle(
        slug=slug,
        article_dir=article_dir,
        repository_relative_path=rel_article,
        source_tree=source_path,
        tree_sha256=sha256.lower(),
        entrypoint=entrypoint,
        cost_hint=cost_hint,
        source_role=resolved_role,
        manifest_source=manifest_source,
    )


def discover_articles(
    paths: Sequence[str | os.PathLike[str]],
    *,
    repository_root: Path,
    source_role: str = "latex-source-tree",
) -> tuple[DiscoveredArticle, ...]:
    """Discover deposited articles from inventory.jsonl, catalog dirs, article.json, or article dirs.

    Pure planning function: reads manifests only and creates no directories.
    """
    root = repository_root.expanduser().resolve()
    if not root.is_dir():
        raise InventoryPlanError(f"repository root does not exist: {root}")
    if not paths:
        raise InventoryPlanError("at least one inventory or article path is required")

    discovered: list[DiscoveredArticle] = []
    seen_dirs: set[str] = set()

    for raw in paths:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        if not resolved.exists():
            raise InventoryPlanError(f"selection path not found: {raw}")
        _assert_no_reparse_in_descendant(resolved, root)

        if resolved.is_dir():
            inventory_file = resolved / "inventory.jsonl"
            article_file = resolved / "article.json"
            if inventory_file.is_file():
                targets = [(inventory_file, True)]
            elif article_file.is_file():
                targets = [(article_file, False)]
            else:
                raise InventoryPlanError(
                    f"directory contains neither inventory.jsonl nor article.json: {resolved}"
                )
        elif resolved.name == "inventory.jsonl":
            targets = [(resolved, True)]
        elif resolved.name == "article.json":
            targets = [(resolved, False)]
        else:
            raise InventoryPlanError(
                f"expected inventory.jsonl, article.json, or a catalog/article directory: {resolved}"
            )

        for manifest_path, is_inventory in targets:
            if is_inventory:
                store = JsonlStore(str(manifest_path))
                for record in store:
                    if not isinstance(record, Mapping) or record.get("__type__") == "header":
                        continue
                    article = _article_from_record(
                        record,
                        base_dir=manifest_path.parent,
                        from_inventory=True,
                        repository_root=root,
                        source_role=source_role,
                        manifest_source=str(manifest_path),
                    )
                    key = os.path.normcase(str(article.source_tree))
                    if key not in seen_dirs:
                        seen_dirs.add(key)
                        discovered.append(article)
            else:
                try:
                    record = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as error:
                    raise InventoryPlanError(f"cannot read {manifest_path}: {error}") from error
                if not isinstance(record, Mapping):
                    raise InventoryPlanError(f"{manifest_path}: expected JSON object")
                article = _article_from_record(
                    record,
                    base_dir=manifest_path.parent,
                    from_inventory=False,
                    repository_root=root,
                    source_role=source_role,
                    manifest_source=str(manifest_path),
                )
                key = os.path.normcase(str(article.source_tree))
                if key not in seen_dirs:
                    seen_dirs.add(key)
                    discovered.append(article)

    if not discovered:
        raise InventoryPlanError("inventory discovery produced zero articles")
    return tuple(discovered)


def plan_assignments(
    articles: Sequence[DiscoveredArticle],
    *,
    engine: str,
    run_dir: Path,
) -> tuple[ArticleAssignment, ...]:
    """Build deterministic job IDs, attempt IDs, and output/temp paths without touching disk."""
    validate_engine_name(engine)
    resolved_run = run_dir.expanduser().resolve()
    assignments: list[ArticleAssignment] = []

    for article in articles:
        identity_material = "\n".join(
            (
                f"engine={engine}",
                f"article={article.repository_relative_path}",
                f"tree={article.tree_sha256}",
            )
        )
        digest = _sha256_hex(identity_material, length=12)
        job_id = f"inventory:{engine}:{article.repository_relative_path}#{digest}"
        attempt_id = _sha256_hex(f"{resolved_run}\n{job_id}", length=64)
        leaf = _safe_address_leaf(article.slug, digest)
        job_dir = resolved_run / "jobs" / leaf
        temp_dir = resolved_run / "temp" / leaf
        json_scratch_dir = temp_dir / "jsonl-scratch"
        record_rel = f"jobs/{leaf}/run.json"
        assignments.append(
            ArticleAssignment(
                job_id=job_id,
                attempt_id=attempt_id,
                address_leaf=leaf,
                article=article,
                run_dir=resolved_run,
                job_dir=job_dir,
                temp_dir=temp_dir,
                json_scratch_dir=json_scratch_dir,
                record_rel_path=record_rel,
                record_path=job_dir / "run.json",
                stdout_path=job_dir / "worker.stdout.log",
                stderr_path=job_dir / "worker.stderr.log",
                assignment_path=job_dir / "assignment.json",
            )
        )
    return tuple(assignments)


def resolve_artifact_run_dir(run_dir: Path, *, repository_root: Path) -> Path:
    """Resolve ``run_dir`` and ensure it is strictly inside ``<repository_root>/artifacts``."""
    root = repository_root.expanduser().resolve()
    artifacts = (root / "artifacts").resolve()
    candidate = run_dir if run_dir.is_absolute() else (root / run_dir)
    resolved = candidate.resolve()
    if resolved == artifacts or not resolved.is_relative_to(artifacts):
        raise InventoryPlanError(f"run_dir must be a descendant of {artifacts}: {resolved}")
    return resolved


def mint_engine_run_dir(repository_root: Path, engine: str) -> Path:
    """Atomically allocate ``artifacts/<engine>/YYYYMMDD_HHmmss[_NN]``."""
    validate_engine_name(engine)
    root = repository_root.expanduser().resolve()
    artifacts = (root / "artifacts").resolve()
    if not artifacts.is_dir():
        raise InventoryPlanError(f"repository artifacts directory not found: {artifacts}")
    tier = artifacts / engine
    tier.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    for serial in range(100):
        name = stamp if serial == 0 else f"{stamp}_{serial:02d}"
        candidate = tier / name
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise InventoryPlanError(f"could not mint unique run directory under {tier} for stamp {stamp}")
