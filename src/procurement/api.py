"""Shared typed atomic command API and thin fluent handles for Python, CLI, and MCP."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jsonl_engine.inventory_catalog import InventoryCatalogResult
from procurement.domain.acquisition.planning import (
    ArtifactAcquisitionRequest,
    ArtifactKind,
    ArtifactPlanSummary,
)
from procurement.domain.acquisition.receipts import AcquisitionResult
from procurement.domain.base import DomainModel
from procurement.domain.discovery import (
    RelatedResponse,
    ResolveResponse,
    SearchRequest,
    SearchResponse,
)
from procurement.domain.materialization import (
    LocalMetadata,
    SourceMaterializationRequest,
    SourceMaterializationResult,
)
from procurement.domain.works import WorkRecord
from procurement.identifiers import sanitize_slug
from procurement.operations.catalogs import ArticleCatalogSnapshot
from procurement.operations.enrich import ArticleEnrichmentRequest, ArticleEnrichmentResult
from procurement.operations.inspect import ArchiveInspection, LeafInspectionResult
from procurement.operations.local_import import LocalImportRequest
from procurement.operations.pdf_catalog import (
    LegacyAdoptionResult,
    PdfEnrichResult,
    PdfScanResult,
)
from procurement.source.pdf import PdfSourceInspection

if TYPE_CHECKING:
    from procurement.application import ProcurementApplication


class WorkspaceInfo(DomainModel):
    """Single read-only introspection snapshot of providers, shelves, and inboxes."""

    providers: tuple[dict[str, Any], ...]
    shelves: tuple[dict[str, Any], ...]
    inboxes: tuple[str, ...]


def _resolve_forms(*, latex: bool, pdf: bool, html: bool) -> tuple[ArtifactKind, ...]:
    forms: list[ArtifactKind] = []
    if latex:
        forms.append("source")
    if pdf:
        forms.append("pdf")
    if html:
        forms.append("html")
    if not forms:
        raise ValueError("at least one form must be requested (latex, pdf, or html)")
    return tuple(forms)


class QueryApi:
    """Read-only remote bibliographic search, lookup, identification, and graph traversal."""

    def __init__(self, app: "ProcurementApplication") -> None:
        self._app = app

    async def search(
        self,
        query: str,
        *,
        provider: str = "all",
        start: int = 0,
        limit: int = 25,
        filters: tuple[str, ...] = (),
        categories: tuple[str, ...] = (),
        date_from: date | None = None,
        date_to: date | None = None,
        resource_type: str | None = None,
        sort: str | None = None,
    ) -> SearchResponse:
        request = SearchRequest(
            query=query,
            start=start,
            limit=limit,
            filters=filters,
            categories=categories,
            date_from=date_from,
            date_to=date_to,
            resource_type=resource_type,
            sort=sort,
        )
        return await self._app.discovery.search(request, source=provider)

    async def lookup(self, id: str, *, provider: str = "openalex") -> WorkRecord:
        return await self._app.discovery.get_work(id, source=provider)

    async def identify(self, ref: str, *, provider: str = "openalex") -> ResolveResponse:
        return await self._app.discovery.resolve(ref, source=provider)

    async def cited_by(
        self,
        id: str,
        *,
        provider: str | None = None,
        limit: int = 25,
    ) -> RelatedResponse:
        return await self._app.discovery.related(
            id, kind="citations", source=provider, limit=limit
        )

    async def references(
        self,
        id: str,
        *,
        provider: str | None = None,
        limit: int = 25,
    ) -> RelatedResponse:
        return await self._app.discovery.related(
            id, kind="references", source=provider, limit=limit
        )

    async def similar(
        self,
        id: str,
        *,
        provider: str = "semanticscholar",
        limit: int = 25,
    ) -> RelatedResponse:
        return await self._app.discovery.related(
            id, kind="recommendations", source=provider, limit=limit
        )


class ArticleHandle:
    """Thin fluent handle bound to one (shelf, slug/id) delegating to atomic ArticleApi verbs."""

    def __init__(self, api: "ArticleApi", identifier: str, *, shelf: str) -> None:
        self._api = api
        self.identifier = identifier
        self.shelf = shelf

    async def fetch(
        self,
        *,
        provider: str = "arxiv",
        latex: bool = True,
        pdf: bool = True,
        html: bool = True,
        dry_run: bool = False,
    ) -> ArtifactPlanSummary | AcquisitionResult:
        return await self._api.fetch(
            self.identifier,
            provider=provider,
            shelf=self.shelf,
            latex=latex,
            pdf=pdf,
            html=html,
            dry_run=dry_run,
        )

    def inspect(self, *, include_front_matter: bool = True) -> LeafInspectionResult:
        result = self._api.inspect(
            shelf=self.shelf,
            slug=self.identifier,
            include_front_matter=include_front_matter,
        )
        assert isinstance(result, LeafInspectionResult)
        return result

    async def enrich(
        self,
        *,
        doi: str | None = None,
        curated: Mapping[str, Any] | None = None,
        fallback_sources: tuple[str, ...] | None = None,
        force: bool = False,
    ) -> ArticleEnrichmentResult:
        return await self._api.enrich(
            self.shelf,
            self.identifier,
            doi=doi,
            curated=curated,
            fallback_sources=fallback_sources,
            force=force,
        )

    async def materialize(
        self,
        *,
        force: bool = False,
        strict_latex: bool = False,
        main_tex: str | None = None,
        adopt_unreceipted: bool = True,
    ) -> SourceMaterializationResult:
        return await self._api.materialize(
            self.shelf,
            self.identifier,
            force=force,
            strict_latex=strict_latex,
            main_tex=main_tex,
            adopt_unreceipted=adopt_unreceipted,
        )


class ArticleApi:
    """Atomic single-leaf lifecycle verbs (fetch, stage, inspect, enrich, materialize)."""

    def __init__(self, app: "ProcurementApplication") -> None:
        self._app = app

    def __call__(self, slug_or_id: str, *, shelf: str) -> ArticleHandle:
        return ArticleHandle(self, slug_or_id, shelf=shelf)

    async def fetch(
        self,
        id: str,
        *,
        provider: str = "arxiv",
        shelf: str | None = None,
        latex: bool = True,
        pdf: bool = True,
        html: bool = True,
        dry_run: bool = False,
    ) -> ArtifactPlanSummary | AcquisitionResult:
        if self._app.acquisition is None:
            raise RuntimeError("acquisition service is not configured")
        artifacts = _resolve_forms(latex=latex, pdf=pdf, html=html)
        request = ArtifactAcquisitionRequest(
            provider=provider,
            identifier=id,
            artifacts=artifacts,
            catalog=shelf,
        )
        if dry_run:
            return await self._app.acquisition.plan(request)
        return await self._app.acquisition.acquire(request)

    async def stage(
        self,
        file: str | Path,
        *,
        shelf: str | None = None,
        slug: str | None = None,
        inbox: str | None = None,
        cleanup: bool = False,
    ) -> AcquisitionResult:
        if self._app.local_import is None:
            raise RuntimeError("local staging service is not configured")
        resolved_slug = slug if slug is not None else sanitize_slug(Path(str(file)).stem)
        if inbox is not None:
            return await self._app.local_import.import_artifact(
                LocalImportRequest(
                    inbox=inbox,
                    leaf=str(file),
                    deposit_slug=resolved_slug,
                    catalog=shelf,
                    cleanup=cleanup,
                )
            )
        return await self._app.local_import.stage_path(
            file,
            deposit_slug=resolved_slug,
            catalog=shelf,
            cleanup=cleanup,
        )

    def inspect(
        self,
        target: str | Path | None = None,
        *,
        shelf: str | None = None,
        slug: str | None = None,
        include_front_matter: bool = True,
    ) -> LeafInspectionResult | PdfSourceInspection | ArchiveInspection:
        if self._app.inspection is None:
            raise RuntimeError("inspection service is not configured")
        if shelf is not None and slug is not None:
            return self._app.inspection.inspect_leaf(
                shelf, slug, include_front_matter=include_front_matter
            )
        if target is None:
            raise ValueError("inspect requires either (shelf, slug) or a local file target")
        return self._app.inspection.inspect_file(
            target, include_front_matter=include_front_matter
        )

    async def enrich(
        self,
        shelf: str,
        slug: str,
        *,
        doi: str | None = None,
        curated: Mapping[str, Any] | None = None,
        fallback_sources: tuple[str, ...] | None = None,
        force: bool = False,
    ) -> ArticleEnrichmentResult:
        if self._app.enrichment is None:
            raise RuntimeError("enrichment service is not configured")
        return await self._app.enrichment.enrich(
            ArticleEnrichmentRequest(
                shelf=shelf,
                slug=slug,
                doi=doi,
                curated=dict(curated) if curated is not None else None,
                fallback_sources=fallback_sources,
                force=force,
            )
        )

    async def materialize(
        self,
        shelf: str,
        slug: str,
        *,
        force: bool = False,
        strict_latex: bool = False,
        main_tex: str | None = None,
        adopt_unreceipted: bool = True,
    ) -> SourceMaterializationResult:
        if self._app.materialization is None:
            raise RuntimeError("materialization service is not configured")
        return await self._app.materialization.materialize(
            SourceMaterializationRequest(
                catalog=shelf,
                acquisition_slug=slug,
                main_tex=main_tex,
                metadata=LocalMetadata(),
                rebuild=force,
                strict_latex=strict_latex,
                adopt_unreceipted=adopt_unreceipted,
            )
        )


class InventoryHandle:
    """Thin fluent handle bound to one shelf delegating to atomic InventoryApi verbs."""

    def __init__(self, api: "InventoryApi", shelf: str) -> None:
        self._api = api
        self.shelf = shelf

    def status(self) -> ArticleCatalogSnapshot:
        return self._api.status(self.shelf)

    def build(self, *, recursive: bool = False, force: bool = False) -> InventoryCatalogResult:
        return self._api.build(self.shelf, recursive=recursive, force=force)

    def scan(
        self,
        *,
        recursive: bool = False,
        force: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> PdfScanResult:
        return self._api.scan(
            self.shelf,
            recursive=recursive,
            force=force,
            offset=offset,
            limit=limit,
        )

    async def enrich(
        self,
        slug: str,
        *,
        doi: str | None = None,
        curated: Mapping[str, Any] | None = None,
        fallback_sources: tuple[str, ...] | None = None,
    ) -> PdfEnrichResult:
        return await self._api.enrich(
            self.shelf,
            slug,
            doi=doi,
            curated=curated,
            fallback_sources=fallback_sources,
        )

    def adopt_legacy(
        self, *, recursive: bool = True, dry_run: bool = True
    ) -> LegacyAdoptionResult:
        return self._api.adopt_legacy(self.shelf, recursive=recursive, dry_run=dry_run)


class InventoryApi:
    """Atomic shelf & recursive inventory.jsonl verbs (status, build, scan, enrich, adopt_legacy)."""

    def __init__(self, app: "ProcurementApplication") -> None:
        self._app = app

    def __call__(self, shelf: str) -> InventoryHandle:
        return InventoryHandle(self, shelf)

    def status(self, shelf: str) -> ArticleCatalogSnapshot:
        if self._app.catalogs is None:
            raise RuntimeError("catalog service is not configured")
        return self._app.catalogs.status(shelf)

    def build(
        self,
        shelf: str,
        *,
        recursive: bool = False,
        force: bool = False,
    ) -> InventoryCatalogResult:
        if self._app.catalogs is None:
            raise RuntimeError("catalog service is not configured")
        return self._app.catalogs.build(shelf, recursive=recursive, force=force)

    def scan(
        self,
        shelf: str,
        *,
        recursive: bool = False,
        force: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> PdfScanResult:
        if self._app.pdf_shelves is None:
            raise RuntimeError("PDF shelf service is not configured")
        return self._app.pdf_shelves.scan(
            shelf,
            recursive=recursive,
            force=force,
            offset=offset,
            limit=limit,
        )

    async def enrich(
        self,
        shelf: str,
        slug: str,
        *,
        doi: str | None = None,
        curated: Mapping[str, Any] | None = None,
        fallback_sources: tuple[str, ...] | None = None,
    ) -> PdfEnrichResult:
        if self._app.pdf_shelves is None:
            raise RuntimeError("PDF shelf service is not configured")
        return await self._app.pdf_shelves.enrich(
            shelf,
            slug,
            doi=doi,
            curated=curated,
            fallback_sources=fallback_sources,
        )

    def adopt_legacy(
        self,
        shelf: str,
        *,
        recursive: bool = True,
        dry_run: bool = True,
    ) -> LegacyAdoptionResult:
        if self._app.pdf_shelves is None:
            raise RuntimeError("PDF shelf service is not configured")
        return self._app.pdf_shelves.adopt_legacy(
            shelf,
            recursive=recursive,
            dry_run=dry_run,
        )


class ProcurementApi:
    """Unified typed atomic + fluent command surface shared by Python, CLI, and MCP."""

    def __init__(self, app: "ProcurementApplication") -> None:
        self._app = app
        self.query = QueryApi(app)
        self.article = ArticleApi(app)
        self.inventory = InventoryApi(app)

    def info(self) -> WorkspaceInfo:
        providers = tuple(
            item.model_dump(mode="json") for item in self._app.providers.describe()
        )
        shelves = tuple(
            {"name": item.name}
            for item in (self._app.catalogs.catalogs() if self._app.catalogs is not None else ())
        )
        inboxes = (
            self._app.local_import.inbox_names if self._app.local_import is not None else ()
        )
        return WorkspaceInfo(providers=providers, shelves=shelves, inboxes=inboxes)


__all__ = [
    "ArticleApi",
    "ArticleHandle",
    "InventoryApi",
    "InventoryHandle",
    "ProcurementApi",
    "QueryApi",
    "WorkspaceInfo",
]
