"""Genuinely read-only inspection for bare artifact files and shelf leaves.

Never acquires write locks, never runs acquisition journal recovery, and never creates or deletes
files on disk.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from procurement.domain.deposits import validate_deposit_slug
from procurement.source.contracts import ArchiveLimits, LatexSourceError
from procurement.source.latex import inspect_latex_source_tree
from procurement.source.pdf import PdfSourceInspection, inspect_pdf
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.safety import is_link_or_reparse

_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class ArchiveInspection:
    """Read-only summary of one gzip/tar.gz source archive without extracting to disk."""

    path: str
    filename: str
    bytes: int
    sha256: str
    valid_gzip_header: bool
    archive_kind: str | None = None
    entry_count: int | None = None
    tex_entries: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "filename": self.filename,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "valid_gzip_header": self.valid_gzip_header,
            "archive_kind": self.archive_kind,
            "entry_count": self.entry_count,
            "tex_entries": list(self.tex_entries),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class LeafInspectionResult:
    """Read-only structural snapshot of one shelf leaf directory."""

    shelf: str
    slug: str
    leaf_dir: str
    exists: bool
    present_forms: tuple[str, ...] = ()
    has_acquisition_receipt: bool = False
    acquisition_summary: dict[str, Any] | None = None
    has_api_metadata: bool = False
    api_metadata_summary: dict[str, Any] | None = None
    has_curated_metadata: bool = False
    curated_metadata_summary: dict[str, Any] | None = None
    has_article_manifest: bool = False
    article_summary: dict[str, Any] | None = None
    pdf_inspection: PdfSourceInspection | None = None
    latex_summary: dict[str, Any] | None = None
    orphaned_partials: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def as_dict(self, *, include_front_matter: bool = True) -> dict[str, Any]:
        return {
            "shelf": self.shelf,
            "slug": self.slug,
            "leaf_dir": self.leaf_dir,
            "exists": self.exists,
            "present_forms": list(self.present_forms),
            "has_acquisition_receipt": self.has_acquisition_receipt,
            "acquisition_summary": self.acquisition_summary,
            "has_api_metadata": self.has_api_metadata,
            "api_metadata_summary": self.api_metadata_summary,
            "has_curated_metadata": self.has_curated_metadata,
            "curated_metadata_summary": self.curated_metadata_summary,
            "has_article_manifest": self.has_article_manifest,
            "article_summary": self.article_summary,
            "pdf_inspection": (
                self.pdf_inspection.as_dict(include_front_matter=include_front_matter)
                if self.pdf_inspection is not None
                else None
            ),
            "latex_summary": self.latex_summary,
            "orphaned_partials": list(self.orphaned_partials),
            "warnings": list(self.warnings),
        }


def inspect_archive_readonly(path: str | Path) -> ArchiveInspection:
    """Inspect a gzip or tar+gzip archive read-only without writing anything to disk."""

    target = Path(path)
    info = os.stat(target, follow_symlinks=False)
    if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"archive path is not a physical regular file: '{target}'")

    digest = hashlib.sha256()
    total_bytes = 0
    header = b""
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_BYTES)
            if not chunk:
                break
            if len(header) < 2:
                header += chunk[: 2 - len(header)]
            digest.update(chunk)
            total_bytes += len(chunk)

    valid_gzip = header == b"\x1f\x8b"
    if not valid_gzip:
        return ArchiveInspection(
            path=str(target),
            filename=target.name,
            bytes=total_bytes,
            sha256=digest.hexdigest(),
            valid_gzip_header=False,
            warnings=("file does not start with gzip magic bytes",),
        )

    warnings: list[str] = []
    archive_kind: str | None = None
    entry_count: int | None = None
    tex_entries: list[str] = []
    try:
        with tarfile.open(target, mode="r:gz") as tar:
            members = tar.getmembers()
            archive_kind = "tar+gzip"
            entry_count = len(members)
            tex_entries = sorted(
                m.name for m in members if m.isfile() and m.name.casefold().endswith(".tex")
            )[:50]
    except tarfile.ReadError:
        try:
            with gzip.open(target, "rb") as gz:
                sample = gz.read(4096)
            if sample:
                archive_kind = "single-tex+gzip"
                entry_count = 1
        except Exception as exc:
            warnings.append(f"gzip stream read failed: {exc}")
    except Exception as exc:
        warnings.append(f"archive read failed: {exc}")

    return ArchiveInspection(
        path=str(target),
        filename=target.name,
        bytes=total_bytes,
        sha256=digest.hexdigest(),
        valid_gzip_header=True,
        archive_kind=archive_kind,
        entry_count=entry_count,
        tex_entries=tuple(tex_entries),
        warnings=tuple(warnings),
    )


def _read_json_readonly(path: Path, warnings: list[str], *, label: str) -> dict[str, Any] | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        warnings.append(f"cannot stat {label}: {exc}")
        return None
    if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
        warnings.append(f"{label} is not a regular file")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        warnings.append(f"{label} is not valid JSON: {exc}")
        return None
    if not isinstance(data, dict):
        warnings.append(f"{label} is not a JSON object")
        return None
    return data


class ArticleInspectionService:
    """Pure read-only inspection over local files and shelf leaves."""

    def __init__(
        self,
        catalog_roots: ArticleCatalogRoots,
        *,
        archive_limits: ArchiveLimits | None = None,
    ) -> None:
        self._catalog_roots = catalog_roots
        self._archive_limits = archive_limits or ArchiveLimits()

    def inspect_file(
        self,
        path: str | Path,
        *,
        include_front_matter: bool = True,
    ) -> PdfSourceInspection | ArchiveInspection:
        """Inspect one bare PDF or gzip archive file read-only."""
        target = Path(path)
        if target.suffix.casefold() == ".pdf":
            return inspect_pdf(target, include_front_matter=include_front_matter)
        return inspect_archive_readonly(target)

    def inspect_leaf(
        self,
        shelf: str,
        slug: str,
        *,
        include_front_matter: bool = True,
    ) -> LeafInspectionResult:
        """Inspect one shelf leaf directory strictly read-only without recovery or writes."""

        clean_slug = validate_deposit_slug(slug)
        descriptor = self._catalog_roots.resolve(shelf, create=False)
        leaf_dir = Path(descriptor.catalog_dir) / clean_slug
        if not leaf_dir.exists() or not leaf_dir.is_dir():
            return LeafInspectionResult(
                shelf=descriptor.name,
                slug=clean_slug,
                leaf_dir=str(leaf_dir),
                exists=False,
            )

        info = os.stat(leaf_dir, follow_symlinks=False)
        if is_link_or_reparse(info):
            raise ValueError(f"leaf directory must not be a symlink or reparse point: '{leaf_dir}'")

        warnings: list[str] = []
        children = sorted(os.listdir(leaf_dir), key=str.casefold)
        orphaned_partials = tuple(
            name
            for name in children
            if name.endswith((".part", ".tmp")) or ".tmp." in name
        )

        # Present forms on disk (both receipted and unreceipted).
        forms: list[str] = []
        pdf_candidates = [
            name
            for name in children
            if name.casefold().endswith(".pdf") and (leaf_dir / name).is_file()
        ]
        archive_candidates = [
            name
            for name in children
            if name.casefold().endswith((".tar.gz", ".tgz", ".gz"))
            and (leaf_dir / name).is_file()
        ]
        tex_dir = leaf_dir / f"{clean_slug}-tex"
        html_dir = leaf_dir / f"{clean_slug}-html"
        if archive_candidates or tex_dir.is_dir():
            forms.append("latex")
        if pdf_candidates:
            forms.append("pdf")
        if html_dir.is_dir():
            forms.append("html")

        # Read acquisition.json (without running recovery!).
        acq_data = _read_json_readonly(leaf_dir / "acquisition.json", warnings, label="acquisition.json")
        acq_summary: dict[str, Any] | None = None
        if acq_data is not None:
            acq_summary = {
                "slug": acq_data.get("slug"),
                "artifact": acq_data.get("artifact"),
                "forms": [
                    {
                        "kind": f.get("kind"),
                        "path": f.get("path"),
                        "custody": f.get("custody"),
                        "bytes": f.get("bytes"),
                        "sha256": f.get("sha256"),
                    }
                    for f in (acq_data.get("forms") or [])
                    if isinstance(f, dict)
                ],
            }

        # Read API metadata sidecar if present.
        api_meta = _read_json_readonly(
            leaf_dir / f"{clean_slug}.api-metadata.json",
            warnings,
            label=f"{clean_slug}.api-metadata.json",
        )
        api_summary: dict[str, Any] | None = None
        if api_meta is not None:
            art = api_meta.get("article") if isinstance(api_meta.get("article"), dict) else {}
            ids = art.get("identifiers") if isinstance(art.get("identifiers"), dict) else {}
            sel = api_meta.get("selected") if isinstance(api_meta.get("selected"), dict) else {}
            api_summary = {
                "route": api_meta.get("route"),
                "provider": sel.get("provider"),
                "title": art.get("title"),
                "doi": ids.get("doi"),
                "arxiv_versioned": ids.get("arxiv_versioned"),
            }

        # Read curated metadata sidecar if present.
        curated_meta = _read_json_readonly(
            leaf_dir / f"{clean_slug}.curated-metadata.json",
            warnings,
            label=f"{clean_slug}.curated-metadata.json",
        )
        curated_summary: dict[str, Any] | None = None
        if curated_meta is not None:
            curated_summary = {
                "provenance": curated_meta.get("provenance"),
                "title": curated_meta.get("title"),
                "authors": curated_meta.get("authors"),
                "journal": curated_meta.get("journal"),
                "doi": curated_meta.get("doi"),
                "isbn": curated_meta.get("isbn"),
            }

        # Read article.json if present.
        article_data = _read_json_readonly(leaf_dir / "article.json", warnings, label="article.json")
        article_summary: dict[str, Any] | None = None
        if article_data is not None:
            val = article_data.get("validation") if isinstance(article_data.get("validation"), dict) else {}
            ids = article_data.get("identifiers") if isinstance(article_data.get("identifiers"), dict) else {}
            article_summary = {
                "state": article_data.get("state"),
                "title": article_data.get("title"),
                "doi": ids.get("doi"),
                "arxiv_versioned": ids.get("arxiv_versioned"),
                "validation_status": val.get("status"),
                "publication": val.get("publication"),
                "form_roles": [
                    f.get("role")
                    for f in (article_data.get("source_forms") or [])
                    if isinstance(f, dict)
                ],
            }

        # Inspect PDF bytes if present (prefer canonical <slug>.pdf).
        pdf_insp: PdfSourceInspection | None = None
        if pdf_candidates:
            canonical_pdf = f"{clean_slug}.pdf"
            chosen_pdf = canonical_pdf if canonical_pdf in pdf_candidates else pdf_candidates[0]
            try:
                pdf_insp = inspect_pdf(
                    leaf_dir / chosen_pdf,
                    include_front_matter=include_front_matter,
                )
            except Exception as exc:
                warnings.append(f"PDF inspection failed for {chosen_pdf}: {exc}")

        # Inspect expanded LaTeX tree read-only if present.
        latex_summary: dict[str, Any] | None = None
        if tex_dir.is_dir():
            try:
                insp = inspect_latex_source_tree(tex_dir, limits=self._archive_limits)
                latex_summary = {
                    "entrypoint": insp.entrypoint,
                    "entrypoint_selection": insp.entrypoint_selection,
                    "file_count": insp.file_count,
                    "tex_file_count": insp.tex_file_count,
                    "tree_sha256": insp.tree_sha256,
                    "non_utf8_files": [
                        {"path": f.path, "fallback_encoding": f.fallback_encoding}
                        for f in insp.non_utf8_files
                    ],
                    "unresolved_input_count": len(insp.unresolved_inputs),
                    "embedded_title": insp.embedded_metadata.title_tex,
                    "embedded_authors": list(insp.embedded_metadata.authors_tex),
                    "candidate_doi": insp.embedded_metadata.doi,
                }
            except LatexSourceError as exc:
                warnings.append(f"LaTeX tree inspection error: {exc}")

        return LeafInspectionResult(
            shelf=descriptor.name,
            slug=clean_slug,
            leaf_dir=str(leaf_dir),
            exists=True,
            present_forms=tuple(forms),
            has_acquisition_receipt=acq_data is not None,
            acquisition_summary=acq_summary,
            has_api_metadata=api_meta is not None,
            api_metadata_summary=api_summary,
            has_curated_metadata=curated_meta is not None,
            curated_metadata_summary=curated_summary,
            has_article_manifest=article_data is not None,
            article_summary=article_summary,
            pdf_inspection=pdf_insp,
            latex_summary=latex_summary,
            orphaned_partials=orphaned_partials,
            warnings=tuple(warnings),
        )


__all__ = [
    "ArchiveInspection",
    "ArticleInspectionService",
    "LeafInspectionResult",
    "inspect_archive_readonly",
]
