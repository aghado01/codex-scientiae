"""Flat-PDF shelf scanning, durable SHA-256 curation, enrichment, and legacy adoption."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from jsonl_engine.inventory_catalog import (
    InventoryCatalogError,
    build_inventory_tree,
    inspect_inventory_ownership,
)
from jsonl_engine.kinds.curation import CurationRegistry
from jsonl_engine.kinds.inventory import INVENTORY_ENTRY_SCHEMA_ID, InventoryRegistry
from jsonl_engine.reader import JsonlStore
from procurement.domain.base import DomainModel
from procurement.domain.metadata import ArtifactReference
from procurement.errors import MetadataError
from procurement.identifiers import is_doi, normalize_doi, sanitize_slug
from procurement.operations.enrich import normalize_curated_payload
from procurement.operations.metadata import MetadataService
from procurement.runtime.concurrency import await_boundary
from procurement.source.pdf import inspect_pdf
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.safety import is_link_or_reparse

_CHUNK_BYTES = 1024 * 1024
_CHAPTER_SUBDIVISION_KEYS = frozenset({"source_pdf", "source_sha256", "start_page", "end_page", "chapter_number"})
_LEGACY_BIB_KEYS = frozenset({"filename", "title", "authors", "journal", "doi", "abstract"})


class UnresolvedPdfSummary(DomainModel):
    """Compact context-budgeted summary of one un-enriched flat PDF."""

    slug: str
    address: str
    pages: int | None = None
    pdf_title: str | None = None
    candidate_dois: tuple[str, ...] = ()
    candidate_arxiv_ids: tuple[str, ...] = ()
    candidate_isbns: tuple[str, ...] = ()


class PdfScanResult(DomainModel):
    """Aggregate result of scanning a flat-PDF shelf (paginated unresolved list)."""

    shelf: str
    shelf_dir: str
    inventory_path: str | None
    total: int
    reused: int
    scanned: int
    enriched: int
    unresolved_total: int
    offset: int
    limit: int
    unresolved: tuple[UnresolvedPdfSummary, ...] = ()
    skipped_foreign: tuple[str, ...] = ()
    legacy_unmigrated: tuple[str, ...] = ()


class PdfEnrichResult(DomainModel):
    """Result of enriching one flat-PDF shelf entry via durable curation.jsonl."""

    shelf: str
    slug: str
    address: str
    sha256: str
    provenance: Literal["provider-confirmed", "curated"]
    provider: str | None = None
    title: str | None = None
    doi: str | None = None
    curation_path: str
    inventory_path: str


class LegacyAdoptionFolderPreview(DomainModel):
    """Per-folder preview/outcome for explicit legacy PDF inventory adoption."""

    relative_dir: str
    classification: Literal["legacy-bibliographic", "chapter-subdivision", "owned", "foreign-other"]
    matched_pdfs: int = 0
    unmatched_rows: int = 0
    adopted: bool = False


class LegacyAdoptionResult(DomainModel):
    """Result of previewing or adopting legacy unheaded bibliographic PDF inventories."""

    shelf: str
    dry_run: bool
    adopted_folders: int
    adopted_records: int
    skipped_chapter_inventories: tuple[str, ...] = ()
    folders: tuple[LegacyAdoptionFolderPreview, ...] = ()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_size_and_sha256(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return total, digest.hexdigest()


def classify_foreign_inventory(
    inventory_path: Path,
) -> Literal["chapter-subdivision", "legacy-bibliographic", "foreign-other"]:
    """Classify an unheaded or non-jsonl_engine inventory.jsonl without mutating it."""
    try:
        with inventory_path.open("r", encoding="utf-8") as handle:
            first_line = handle.readline(64 * 1024).strip()
    except (OSError, UnicodeDecodeError):
        return "foreign-other"
    if not first_line:
        return "foreign-other"
    try:
        row = json.loads(first_line)
    except ValueError:
        return "foreign-other"
    if not isinstance(row, dict):
        return "foreign-other"
    keys = set(row.keys())
    if keys & _CHAPTER_SUBDIVISION_KEYS:
        return "chapter-subdivision"
    if "filename" in keys and (keys & (_LEGACY_BIB_KEYS - {"filename"})):
        return "legacy-bibliographic"
    return "foreign-other"


def _load_curation_map(directory: Path) -> dict[str, dict[str, Any]]:
    curation_path = directory / "curation.jsonl"
    if not curation_path.is_file():
        return {}
    registry = CurationRegistry(target_dir=str(directory))
    records: dict[str, dict[str, Any]] = {}
    for row in registry.open_store():
        if isinstance(row, dict) and row.get("__type__") != "header":
            digest = row.get("sha256")
            if isinstance(digest, str):
                records[digest.casefold()] = row
    return records


def _load_owned_inventory_map(directory: Path) -> dict[tuple[str, str], dict[str, Any]]:
    inv_path = directory / "inventory.jsonl"
    if inspect_inventory_ownership(str(inv_path)) != "inventory":
        return {}
    mapping: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        store = JsonlStore(str(inv_path))
        for row in store:
            if not isinstance(row, dict) or row.get("__type__") == "header":
                continue
            address = row.get("address")
            forms = row.get("source_forms")
            if not isinstance(address, str) or not isinstance(forms, list):
                continue
            pdf_form = next(
                (f for f in forms if isinstance(f, dict) and f.get("role") == "pdf-source"),
                None,
            )
            if pdf_form and isinstance(pdf_form.get("sha256"), str):
                mapping[(address.casefold(), pdf_form["sha256"].casefold())] = row
    except Exception:
        return {}
    return mapping


def _build_flat_pdf_entry(
    *,
    pdf_path: Path,
    slug: str,
    size: int,
    sha256: str,
    curation: dict[str, Any] | None,
    pdf_info: dict[str, Any],
    initialized_utc: str,
) -> dict[str, Any]:
    title: str | None = pdf_info.get("pdf_title")
    authors: list[str] = list(pdf_info.get("pdf_authors") or [])
    abstract: str | None = None
    journal: str | None = None
    published: str | None = None
    identifiers: dict[str, Any] = {
        "arxiv": None,
        "arxiv_versioned": None,
        "doi": None,
    }
    evidence: dict[str, Any] = {
        "provider_metadata": [],
        "package_control_files": [],
        "pdf_source": {
            "page_count": pdf_info.get("page_count"),
            "pdf_title": pdf_info.get("pdf_title"),
            "pdf_authors": list(pdf_info.get("pdf_authors") or []),
            "candidate_dois": list(pdf_info.get("candidate_dois") or []),
            "candidate_arxiv_ids": list(pdf_info.get("candidate_arxiv_ids") or []),
            "candidate_isbns": list(pdf_info.get("candidate_isbns") or []),
            "warnings": list(pdf_info.get("warnings") or []),
        },
    }

    if curation is not None:
        if curation.get("title") is not None:
            title = curation["title"]
        if curation.get("authors"):
            authors = list(curation["authors"])
        if curation.get("abstract") is not None:
            abstract = curation["abstract"]
        if curation.get("journal") is not None:
            journal = curation["journal"]
        if curation.get("published") is not None:
            published = curation["published"]
        elif curation.get("year") is not None:
            published = str(curation["year"])
        if curation.get("doi") is not None:
            identifiers["doi"] = curation["doi"]
        if curation.get("arxiv") is not None:
            identifiers["arxiv"] = curation["arxiv"]
        if curation.get("arxiv_versioned") is not None:
            identifiers["arxiv_versioned"] = curation["arxiv_versioned"]
        if curation.get("isbn") is not None:
            identifiers["isbn"] = curation["isbn"]
        evidence["curation"] = {
            "provenance": curation.get("provenance"),
            "provider": curation.get("provider"),
            "updated_utc": curation.get("updated_utc"),
        }

    checks: list[dict[str, Any]] = [
        {"name": "pdf-header-valid", "outcome": "passed"}
        if pdf_info.get("valid_pdf_header", True)
        else {
            "name": "pdf-header-valid",
            "outcome": "waived",
            "reason": "file did not start with %PDF- header",
        }
    ]
    return {
        "schema": INVENTORY_ENTRY_SCHEMA_ID,
        "address": pdf_path.name,
        "state": "source-ready",
        "slug": slug,
        "initialized_utc": initialized_utc,
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "journal": journal,
        "identifiers": identifiers,
        "categories": [],
        "published": published,
        "updated": None,
        "evidence": evidence,
        "source_forms": [
            {
                "role": "pdf-source",
                "path": pdf_path.name,
                "format": "application/pdf",
                "bytes": size,
                "sha256": sha256,
                **(
                    {"pages": pdf_info["page_count"]}
                    if isinstance(pdf_info.get("page_count"), int)
                    else {}
                ),
            }
        ],
        "validation": {
            "status": "valid" if pdf_info.get("valid_pdf_header", True) else "partial",
            "validated_utc": _utc_now(),
            "publication": "published-forms",
            "checks": checks,
        },
    }


def _unique_flat_slug(stem: str, used: set[str]) -> str:
    base = sanitize_slug(stem)
    candidate = base
    counter = 2
    while candidate.casefold() in used:
        candidate = f"{base}_{counter}"
        counter += 1
    used.add(candidate.casefold())
    return candidate


def _is_enriched_row(row: Mapping[str, Any]) -> bool:
    ev = row.get("evidence")
    if isinstance(ev, Mapping) and isinstance(ev.get("curation"), Mapping):
        return True
    ids = row.get("identifiers")
    if isinstance(ids, Mapping) and (ids.get("doi") or ids.get("arxiv")):
        return True
    return False


class PdfShelfService:
    """Flat-PDF shelf scanner, durable SHA-256 curator, and explicit legacy adopter."""

    def __init__(
        self,
        catalog_roots: ArticleCatalogRoots,
        metadata: MetadataService | None = None,
    ) -> None:
        self._catalog_roots = catalog_roots
        self._metadata = metadata

    def scan(
        self,
        shelf: str,
        *,
        recursive: bool = False,
        force: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> PdfScanResult:
        """Incrementally scan flat *.pdf files on a shelf, joining durable curation.jsonl."""
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if limit < 0:
            raise ValueError("limit must be >= 0")
        descriptor = self._catalog_roots.resolve(shelf, create=False)
        root = Path(descriptor.catalog_dir)

        skipped_foreign: list[str] = []
        legacy_unmigrated: list[str] = []
        all_unresolved: list[UnresolvedPdfSummary] = []
        totals = {"total": 0, "reused": 0, "scanned": 0, "enriched": 0}
        published_inventory: str | None = None

        if recursive:
            self._scan_recursive(
                root,
                root,
                force=force,
                totals=totals,
                all_unresolved=all_unresolved,
                skipped_foreign=skipped_foreign,
                legacy_unmigrated=legacy_unmigrated,
            )
            ownership = inspect_inventory_ownership(str(root / "inventory.jsonl"))
            if ownership != "foreign":
                try:
                    built = build_inventory_tree(
                        catalog_dir=str(root),
                        recursive=False,
                        force=True,
                    )
                    published_inventory = built.inventory_path
                except InventoryCatalogError:
                    pass
        else:
            published_inventory = self._scan_single_dir(
                root,
                rel_prefix="",
                force=force,
                totals=totals,
                all_unresolved=all_unresolved,
                skipped_foreign=skipped_foreign,
                legacy_unmigrated=legacy_unmigrated,
            )

        page = tuple(all_unresolved[offset : offset + limit]) if limit > 0 else ()
        return PdfScanResult(
            shelf=descriptor.name,
            shelf_dir=str(root),
            inventory_path=published_inventory,
            total=totals["total"],
            reused=totals["reused"],
            scanned=totals["scanned"],
            enriched=totals["enriched"],
            unresolved_total=len(all_unresolved),
            offset=offset,
            limit=limit,
            unresolved=page,
            skipped_foreign=tuple(sorted(set(skipped_foreign), key=str.casefold)),
            legacy_unmigrated=tuple(sorted(set(legacy_unmigrated), key=str.casefold)),
        )

    def _scan_recursive(
        self,
        base_root: Path,
        current: Path,
        *,
        force: bool,
        totals: dict[str, int],
        all_unresolved: list[UnresolvedPdfSummary],
        skipped_foreign: list[str],
        legacy_unmigrated: list[str],
    ) -> None:
        rel = "" if current == base_root else current.relative_to(base_root).as_posix()
        inv_path = current / "inventory.jsonl"
        ownership = inspect_inventory_ownership(str(inv_path))
        if ownership == "foreign":
            kind = classify_foreign_inventory(inv_path)
            label = rel or "."
            if kind == "legacy-bibliographic":
                legacy_unmigrated.append(label)
            else:
                skipped_foreign.append(label)
            return

        # Skip leaf article directories.
        if (current / "article.json").is_file():
            return

        pdfs = self._list_direct_pdfs(current)
        if pdfs:
            self._scan_single_dir(
                current,
                rel_prefix=rel,
                force=force,
                totals=totals,
                all_unresolved=all_unresolved,
                skipped_foreign=skipped_foreign,
                legacy_unmigrated=legacy_unmigrated,
            )

        subdirs = sorted(
            (
                p
                for p in current.iterdir()
                if p.is_dir() and not is_link_or_reparse(os.stat(p, follow_symlinks=False))
            ),
            key=lambda p: p.name.casefold(),
        )
        for sub in subdirs:
            self._scan_recursive(
                base_root,
                sub,
                force=force,
                totals=totals,
                all_unresolved=all_unresolved,
                skipped_foreign=skipped_foreign,
                legacy_unmigrated=legacy_unmigrated,
            )

        if not pdfs and subdirs and current != base_root:
            # Roll up intermediate directories that have owned child inventories.
            if any(
                inspect_inventory_ownership(str(sub / "inventory.jsonl")) == "inventory"
                for sub in subdirs
            ):
                build_inventory_tree(catalog_dir=str(current), recursive=False, force=True)

    def _scan_single_dir(
        self,
        directory: Path,
        *,
        rel_prefix: str,
        force: bool,
        totals: dict[str, int],
        all_unresolved: list[UnresolvedPdfSummary],
        skipped_foreign: list[str],
        legacy_unmigrated: list[str],
    ) -> str | None:
        inv_path = directory / "inventory.jsonl"
        ownership = inspect_inventory_ownership(str(inv_path))
        if ownership == "foreign":
            kind = classify_foreign_inventory(inv_path)
            label = rel_prefix or directory.name
            if kind == "legacy-bibliographic":
                legacy_unmigrated.append(label)
            else:
                skipped_foreign.append(label)
            return None

        pdfs = self._list_direct_pdfs(directory)
        curation_map = _load_curation_map(directory)
        prior_map = {} if force else _load_owned_inventory_map(directory)
        used_slugs: set[str] = set()
        entries: list[dict[str, Any]] = []

        for pdf_path in pdfs:
            totals["total"] += 1
            size, sha256 = _file_size_and_sha256(pdf_path)
            curation = curation_map.get(sha256.casefold())
            prior = prior_map.get((pdf_path.name.casefold(), sha256.casefold()))

            reused = False
            if prior is not None and not force:
                prior_cur = (
                    prior.get("evidence", {}).get("curation")
                    if isinstance(prior.get("evidence"), dict)
                    else None
                )
                curation_changed = (
                    (curation is not None and (not isinstance(prior_cur, dict) or prior_cur.get("updated_utc") != curation.get("updated_utc")))
                    or (curation is None and prior_cur is not None)
                )
                if not curation_changed:
                    slug = str(prior.get("slug") or sanitize_slug(pdf_path.stem))
                    used_slugs.add(slug.casefold())
                    entry = prior
                    totals["reused"] += 1
                    reused = True

            if not reused:
                insp = inspect_pdf(pdf_path, include_front_matter=False)
                slug = _unique_flat_slug(pdf_path.stem, used_slugs)
                initialized_utc = (
                    str(prior["initialized_utc"])
                    if prior is not None and isinstance(prior.get("initialized_utc"), str)
                    else _utc_now()
                )
                entry = _build_flat_pdf_entry(
                    pdf_path=pdf_path,
                    slug=slug,
                    size=size,
                    sha256=sha256,
                    curation=curation,
                    pdf_info=insp.as_dict(include_front_matter=False),
                    initialized_utc=initialized_utc,
                )
                totals["scanned"] += 1

            entries.append(entry)
            if _is_enriched_row(entry):
                totals["enriched"] += 1
            else:
                pdf_ev = (
                    entry.get("evidence", {}).get("pdf_source")
                    if isinstance(entry.get("evidence"), dict)
                    else {}
                )
                if not isinstance(pdf_ev, dict):
                    pdf_ev = {}
                full_addr = f"{rel_prefix}/{pdf_path.name}" if rel_prefix else pdf_path.name
                all_unresolved.append(
                    UnresolvedPdfSummary(
                        slug=str(entry["slug"]),
                        address=full_addr,
                        pages=pdf_ev.get("page_count"),
                        pdf_title=pdf_ev.get("pdf_title"),
                        candidate_dois=tuple(pdf_ev.get("candidate_dois") or ()),
                        candidate_arxiv_ids=tuple(pdf_ev.get("candidate_arxiv_ids") or ()),
                        candidate_isbns=tuple(pdf_ev.get("candidate_isbns") or ()),
                    )
                )

        registry = InventoryRegistry(target_dir=str(directory))
        return registry.rebuild(entries, overwrite=True)

    @staticmethod
    def _list_direct_pdfs(directory: Path) -> list[Path]:
        pdfs: list[Path] = []
        for entry in sorted(directory.iterdir(), key=lambda p: p.name.casefold()):
            try:
                info = os.stat(entry, follow_symlinks=False)
            except OSError:
                continue
            if is_link_or_reparse(info):
                continue
            if stat.S_ISREG(info.st_mode) and entry.suffix.casefold() == ".pdf":
                pdfs.append(entry)
        return pdfs

    async def enrich(
        self,
        shelf: str,
        slug: str,
        *,
        doi: str | None = None,
        curated: Mapping[str, Any] | None = None,
        fallback_sources: tuple[str, ...] | None = None,
    ) -> PdfEnrichResult:
        """Persist confirmed DOI or curated metadata into curation.jsonl and refresh inventory.jsonl."""
        if doi is None and curated is None:
            raise MetadataError("inventory.enrich requires either doi or curated metadata fields")
        if doi is not None and not is_doi(doi):
            raise MetadataError(f"invalid DOI: {doi!r}")
        canonical_doi = normalize_doi(doi) if doi is not None else None

        descriptor = self._catalog_roots.resolve(shelf, create=False)
        directory = Path(descriptor.catalog_dir)

        pdf_path, resolved_slug, sha256 = await self._run_sync(
            self._locate_flat_pdf, directory, slug
        )

        record_values: dict[str, Any] = {
            "sha256": sha256,
            "updated_utc": _utc_now(),
        }
        provenance: Literal["provider-confirmed", "curated"] = "curated"
        provider_name: str | None = None

        if canonical_doi is not None:
            if self._metadata is None:
                raise MetadataError("MetadataService is required for DOI lookup")
            bundle = await self._metadata.collect_by_doi(
                deposit_slug=resolved_slug,
                artifact=ArtifactReference(
                    provider="manual-import",
                    identifier=resolved_slug,
                    provider_roles=("artifact-access",),
                ),
                doi=canonical_doi,
                fallback_sources=fallback_sources,
            )
            art = bundle.article
            work = bundle.selected.work
            provenance = "provider-confirmed"
            provider_name = bundle.selected.provider
            record_values.update(
                {
                    "provenance": provenance,
                    "provider": provider_name,
                    "title": art.title,
                    "authors": list(art.authors),
                    "abstract": art.abstract,
                    "journal": work.venue,
                    "year": work.year,
                    "published": art.published,
                    "doi": art.identifiers.doi or canonical_doi,
                    "arxiv": art.identifiers.arxiv,
                    "arxiv_versioned": art.identifiers.arxiv_versioned,
                }
            )

        if curated is not None:
            norm = normalize_curated_payload(curated)
            if canonical_doi is None:
                provenance = "curated"
                record_values["provenance"] = "curated"
                record_values["provider"] = None
            for key in (
                "title",
                "authors",
                "abstract",
                "journal",
                "year",
                "published",
                "doi",
                "arxiv",
                "arxiv_versioned",
                "isbn",
                "notes",
            ):
                if key in norm and norm[key] is not None:
                    record_values[key] = norm[key]

        curation_path, inventory_path = await self._run_sync(
            self._persist_curation_and_refresh,
            descriptor.name,
            directory,
            record_values,
        )
        return PdfEnrichResult(
            shelf=descriptor.name,
            slug=resolved_slug,
            address=pdf_path.name,
            sha256=sha256,
            provenance=provenance,
            provider=provider_name,
            title=record_values.get("title"),
            doi=record_values.get("doi"),
            curation_path=curation_path,
            inventory_path=inventory_path,
        )

    def adopt_legacy(
        self,
        shelf: str,
        *,
        recursive: bool = True,
        dry_run: bool = True,
    ) -> LegacyAdoptionResult:
        """Preview or explicitly migrate legacy unheaded bibliographic PDF inventories."""
        descriptor = self._catalog_roots.resolve(shelf, create=False)
        root = Path(descriptor.catalog_dir)

        folders: list[LegacyAdoptionFolderPreview] = []
        skipped_chapters: list[str] = []
        adopted_folders = 0
        adopted_records = 0

        targets: list[Path] = [root]
        if recursive:
            for dirpath, dirnames, _ in os.walk(root):
                dirnames.sort(key=str.casefold)
                for name in list(dirnames):
                    full = Path(dirpath) / name
                    if is_link_or_reparse(os.stat(full, follow_symlinks=False)):
                        dirnames.remove(name)
                        continue
                    targets.append(full)

        seen: set[Path] = set()
        for folder in targets:
            if folder in seen:
                continue
            seen.add(folder)
            inv_path = folder / "inventory.jsonl"
            if not inv_path.is_file():
                continue
            rel = "." if folder == root else folder.relative_to(root).as_posix()
            ownership = inspect_inventory_ownership(str(inv_path))
            if ownership == "inventory":
                folders.append(
                    LegacyAdoptionFolderPreview(relative_dir=rel, classification="owned")
                )
                continue

            kind = classify_foreign_inventory(inv_path)
            if kind == "chapter-subdivision":
                skipped_chapters.append(rel)
                folders.append(
                    LegacyAdoptionFolderPreview(
                        relative_dir=rel, classification="chapter-subdivision"
                    )
                )
                continue
            if kind != "legacy-bibliographic":
                folders.append(
                    LegacyAdoptionFolderPreview(relative_dir=rel, classification="foreign-other")
                )
                continue

            # Parse legacy bibliographic rows and match to physical PDFs in folder.
            matched_curation: dict[str, dict[str, Any]] = _load_curation_map(folder)
            matched_count = 0
            unmatched_count = 0
            curation_reg = CurationRegistry(target_dir=str(folder))
            for raw_line in inv_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    unmatched_count += 1
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("filename"), str):
                    unmatched_count += 1
                    continue
                pdf_file = folder / row["filename"]
                if not pdf_file.is_file():
                    unmatched_count += 1
                    continue
                _, sha256 = _file_size_and_sha256(pdf_file)
                raw_authors = row.get("authors")
                if isinstance(raw_authors, str):
                    authors = [a.strip() for a in raw_authors.split(",") if a.strip()]
                elif isinstance(raw_authors, list):
                    authors = [str(a).strip() for a in raw_authors if str(a).strip()]
                else:
                    authors = []
                raw_doi = row.get("doi")
                doi_val = normalize_doi(raw_doi) if raw_doi and is_doi(raw_doi) else None
                entry = curation_reg.mint(
                    {
                        "sha256": sha256,
                        "provenance": "legacy-adopted",
                        "provider": None,
                        "updated_utc": _utc_now(),
                        "title": str(row["title"]).strip() if row.get("title") else None,
                        "authors": authors,
                        "abstract": str(row["abstract"]).strip() if row.get("abstract") else None,
                        "journal": str(row["journal"]).strip() if row.get("journal") else None,
                        "doi": doi_val,
                    }
                )
                matched_curation[sha256.casefold()] = entry
                matched_count += 1

            did_adopt = False
            if not dry_run and matched_count > 0:
                curation_reg.rebuild(list(matched_curation.values()), overwrite=True)
                # Explicit adoption replaces the legacy unheaded inventory with a headed jsonl_engine inventory.
                inv_path.unlink()
                self._scan_single_dir(
                    folder,
                    rel_prefix=rel if rel != "." else "",
                    force=True,
                    totals={"total": 0, "reused": 0, "scanned": 0, "enriched": 0},
                    all_unresolved=[],
                    skipped_foreign=[],
                    legacy_unmigrated=[],
                )
                did_adopt = True
                adopted_folders += 1
                adopted_records += matched_count

            folders.append(
                LegacyAdoptionFolderPreview(
                    relative_dir=rel,
                    classification="legacy-bibliographic",
                    matched_pdfs=matched_count,
                    unmatched_rows=unmatched_count,
                    adopted=did_adopt,
                )
            )

        return LegacyAdoptionResult(
            shelf=descriptor.name,
            dry_run=dry_run,
            adopted_folders=adopted_folders,
            adopted_records=adopted_records,
            skipped_chapter_inventories=tuple(sorted(skipped_chapters, key=str.casefold)),
            folders=tuple(folders),
        )

    async def _run_sync(self, fn: Any, *args: object) -> Any:
        task = asyncio.create_task(asyncio.to_thread(fn, *args))
        return await await_boundary(task)

    def _locate_flat_pdf(self, directory: Path, slug: str) -> tuple[Path, str, str]:
        pdfs = self._list_direct_pdfs(directory)
        used: set[str] = set()
        for pdf_path in pdfs:
            computed = _unique_flat_slug(pdf_path.stem, used)
            if (
                computed.casefold() == slug.casefold()
                or pdf_path.name.casefold() == slug.casefold()
                or pdf_path.stem.casefold() == slug.casefold()
            ):
                _, sha256 = _file_size_and_sha256(pdf_path)
                return pdf_path, computed, sha256
        raise MetadataError(f"flat PDF {slug!r} not found in shelf '{directory}'")

    def _persist_curation_and_refresh(
        self,
        shelf_name: str,
        directory: Path,
        record_values: dict[str, Any],
    ) -> tuple[str, str]:
        curation_reg = CurationRegistry(target_dir=str(directory))
        existing = _load_curation_map(directory)
        minted = curation_reg.mint(record_values)
        existing[minted["sha256"].casefold()] = minted
        curation_path = curation_reg.rebuild(list(existing.values()), overwrite=True)
        scan_result = self.scan(shelf_name, recursive=False, force=False)
        assert scan_result.inventory_path is not None
        return curation_path, scan_result.inventory_path


__all__ = [
    "LegacyAdoptionFolderPreview",
    "LegacyAdoptionResult",
    "PdfEnrichResult",
    "PdfScanResult",
    "PdfShelfService",
    "UnresolvedPdfSummary",
    "classify_foreign_inventory",
]
