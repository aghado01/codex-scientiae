"""Atomic leaf bibliographic enrichment (exact-ID API lookup or curated sidecar)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import Field, field_validator

from procurement.domain.base import DomainModel
from procurement.domain.deposits import (
    PORTABLE_LEAF_PATTERN,
    validate_catalog_destination,
    validate_deposit_slug,
)
from procurement.domain.metadata import ArtifactReference, DepositMetadataBundle
from procurement.domain.works import WorkIdentityAnchor
from procurement.errors import MetadataError, SourceMaterializationError
from procurement.identifiers import is_doi, normalize_arxiv_id, normalize_doi
from procurement.operations.metadata import MetadataService
from procurement.runtime.concurrency import await_boundary
from procurement.storage.acquisitions import AcquisitionItem
from procurement.storage.source_deposits import SourceDepositStore

_CURATED_FIELDS = frozenset(
    {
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
    }
)


class ArticleEnrichmentRequest(DomainModel):
    """Attach exact-ID provider metadata or curated metadata to one shelf leaf."""

    shelf: str = Field(min_length=1)
    slug: str = Field(min_length=1, json_schema_extra={"pattern": PORTABLE_LEAF_PATTERN})
    doi: str | None = None
    fallback_sources: tuple[str, ...] | None = None
    curated: dict[str, Any] | None = None
    force: bool = False

    @field_validator("shelf", mode="before")
    @classmethod
    def _validate_shelf(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("shelf must be a non-empty string")
        return validate_catalog_destination(value)

    @field_validator("slug", mode="before")
    @classmethod
    def _validate_slug(cls, value: object) -> str:
        return validate_deposit_slug(value)

    @field_validator("doi", mode="before")
    @classmethod
    def _validate_doi(cls, value: object | None) -> str | None:
        if value is None:
            return None
        if not is_doi(value):
            raise ValueError(f"invalid DOI: {value!r}")
        return normalize_doi(value)


class ArticleEnrichmentResult(DomainModel):
    """Compact summary returned after persisting leaf metadata sidecar(s)."""

    shelf: str
    slug: str
    status: Literal["enriched", "already-enriched", "curated"]
    route: str | None = None
    provider: str | None = None
    title: str | None = None
    doi: str | None = None
    arxiv_versioned: str | None = None
    metadata_path: str | None = None
    curated_path: str | None = None
    attempts: tuple[dict[str, Any], ...] = ()


def normalize_curated_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize curated bibliographic metadata fields."""

    unknown = sorted(set(raw) - _CURATED_FIELDS)
    if unknown:
        raise MetadataError(f"unsupported curated metadata field(s): {', '.join(unknown)}")
    payload: dict[str, Any] = {
        "schema": "codex-scientiae/curated-metadata/0.1",
        "provenance": "curated",
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if "title" in raw:
        payload["title"] = str(raw["title"]).strip() if raw["title"] is not None else None
    if "authors" in raw:
        authors = raw["authors"]
        if not isinstance(authors, (list, tuple)) or not all(isinstance(a, str) for a in authors):
            raise MetadataError("curated authors must be a list of strings")
        payload["authors"] = [a.strip() for a in authors if a.strip()]
    if "abstract" in raw:
        payload["abstract"] = str(raw["abstract"]).strip() if raw["abstract"] is not None else None
    if "journal" in raw:
        payload["journal"] = str(raw["journal"]).strip() if raw["journal"] is not None else None
    if "year" in raw:
        year = raw["year"]
        if year is not None and (isinstance(year, bool) or not isinstance(year, int)):
            raise MetadataError("curated year must be an integer or null")
        payload["year"] = year
    if "published" in raw:
        payload["published"] = (
            str(raw["published"]).strip() if raw["published"] is not None else None
        )
    if "doi" in raw:
        if raw["doi"] is None:
            payload["doi"] = None
        else:
            if not is_doi(raw["doi"]):
                raise MetadataError(f"invalid curated DOI: {raw['doi']!r}")
            payload["doi"] = normalize_doi(raw["doi"])
    if "arxiv" in raw:
        payload["arxiv"] = normalize_arxiv_id(raw["arxiv"]) if raw["arxiv"] is not None else None
    if "arxiv_versioned" in raw:
        payload["arxiv_versioned"] = (
            normalize_arxiv_id(raw["arxiv_versioned"])
            if raw["arxiv_versioned"] is not None
            else None
        )
    if "isbn" in raw:
        payload["isbn"] = str(raw["isbn"]).strip() if raw["isbn"] is not None else None
    if "notes" in raw:
        payload["notes"] = str(raw["notes"]).strip() if raw["notes"] is not None else None
    return payload


class ArticleEnrichmentService:
    """Resolve and persist exact-ID API metadata or curated metadata inside one shelf leaf."""

    def __init__(
        self,
        metadata: MetadataService,
        deposits: SourceDepositStore,
    ) -> None:
        self._metadata = metadata
        self._deposits = deposits

    async def enrich(self, request: ArticleEnrichmentRequest) -> ArticleEnrichmentResult:
        """Persist leaf metadata sidecar(s) without mutating article.json or inventory.jsonl."""

        if request.curated is not None and request.doi is None:
            curated = normalize_curated_payload(request.curated)
            return await self._run_sync(
                self._persist_curated_only,
                request.shelf,
                request.slug,
                curated,
            )

        artifact = await self._run_sync(self._read_leaf_artifact, request.shelf, request.slug)
        identity_anchor = (
            WorkIdentityAnchor(kind="doi", value=request.doi)
            if request.doi is not None
            else None
        )

        # Check existing persisted API metadata first (idempotent when identity matches).
        existing = await self._run_sync(
            self._read_existing_bundle,
            request.shelf,
            request.slug,
            artifact,
            identity_anchor,
            request.force,
        )
        bundle: DepositMetadataBundle
        created_api = False
        if existing is not None:
            bundle = existing
        else:
            if request.doi is not None:
                bundle = await self._metadata.collect_by_doi(
                    deposit_slug=request.slug,
                    artifact=artifact,
                    doi=request.doi,
                    fallback_sources=request.fallback_sources,
                )
            else:
                bundle = await self._metadata.collect(
                    deposit_slug=request.slug,
                    artifact_provider=artifact.provider,
                    identifier=artifact.identifier,
                    fallback_sources=request.fallback_sources,
                )
            created_api = True

        curated_payload = (
            normalize_curated_payload(request.curated)
            if request.curated is not None
            else None
        )
        return await self._run_sync(
            self._persist_enrichment,
            request.shelf,
            request.slug,
            artifact,
            identity_anchor,
            bundle,
            curated_payload,
            request.force,
            created_api,
        )

    async def _run_sync(self, fn: Any, *args: object) -> Any:
        task = asyncio.create_task(asyncio.to_thread(fn, *args))
        return await await_boundary(task)

    def _read_leaf_artifact(self, shelf: str, slug: str) -> ArtifactReference:
        with self._deposits.transaction(shelf, slug, create=False) as item:
            if item is None:
                raise SourceMaterializationError(
                    f"shelf {shelf!r} has no leaf directory {slug!r}"
                )
            acq = AcquisitionItem(item.publication_root, slug)
            manifest = acq.read_manifest()
            if manifest is not None:
                return manifest.artifact
            return ArtifactReference(
                provider="manual-import",
                identifier=slug,
                provider_roles=("artifact-access",),
            )

    def _read_existing_bundle(
        self,
        shelf: str,
        slug: str,
        artifact: ArtifactReference,
        identity_anchor: WorkIdentityAnchor | None,
        force: bool,
    ) -> DepositMetadataBundle | None:
        with self._deposits.transaction(shelf, slug, create=False) as item:
            if item is None:
                raise SourceMaterializationError(
                    f"shelf {shelf!r} has no leaf directory {slug!r}"
                )
            if not item.exists(item.metadata_path):
                return None
            if force:
                return None
            return item.read_metadata(
                artifact=artifact,
                identity_anchor=identity_anchor,
            )

    def _persist_curated_only(
        self,
        shelf: str,
        slug: str,
        curated: dict[str, Any],
    ) -> ArticleEnrichmentResult:
        with self._deposits.transaction(shelf, slug, create=False) as item:
            if item is None:
                raise SourceMaterializationError(
                    f"shelf {shelf!r} has no leaf directory {slug!r}"
                )
            curated_path = item.publish_curated_metadata(curated, overwrite=True)
            return ArticleEnrichmentResult(
                shelf=item.catalog,
                slug=slug,
                status="curated",
                route="curated",
                provider=None,
                title=curated.get("title"),
                doi=curated.get("doi"),
                arxiv_versioned=curated.get("arxiv_versioned"),
                metadata_path=(
                    str(item.metadata_path) if item.exists(item.metadata_path) else None
                ),
                curated_path=str(curated_path),
            )

    def _persist_enrichment(
        self,
        shelf: str,
        slug: str,
        artifact: ArtifactReference,
        identity_anchor: WorkIdentityAnchor | None,
        bundle: DepositMetadataBundle,
        curated: dict[str, Any] | None,
        force: bool,
        created_api: bool,
    ) -> ArticleEnrichmentResult:
        with self._deposits.transaction(shelf, slug, create=False) as item:
            if item is None:
                raise SourceMaterializationError(
                    f"shelf {shelf!r} has no leaf directory {slug!r}"
                )
            published = item.replace_metadata(
                bundle,
                artifact=artifact,
                identity_anchor=identity_anchor,
                overwrite=force,
            )
            curated_path: str | None = None
            if curated is not None:
                curated_path = str(item.publish_curated_metadata(curated, overwrite=True))
            elif item.exists(item.curated_metadata_path):
                curated_path = str(item.curated_metadata_path)
            return ArticleEnrichmentResult(
                shelf=item.catalog,
                slug=slug,
                status="enriched" if created_api or curated is not None else "already-enriched",
                route=published.route,
                provider=published.selected.provider,
                title=(curated.get("title") if curated and "title" in curated else published.article.title),
                doi=(curated.get("doi") if curated and "doi" in curated else published.article.identifiers.doi),
                arxiv_versioned=published.article.identifiers.arxiv_versioned,
                metadata_path=str(item.metadata_path),
                curated_path=curated_path,
                attempts=tuple(
                    {
                        "provider": attempt.provider,
                        "status": attempt.status,
                        "error": attempt.error,
                    }
                    for attempt in published.attempts
                ),
            )


__all__ = [
    "ArticleEnrichmentRequest",
    "ArticleEnrichmentResult",
    "ArticleEnrichmentService",
    "normalize_curated_payload",
]
