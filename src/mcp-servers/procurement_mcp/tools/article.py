"""Single-leaf article lifecycle MCP tools."""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from procurement_mcp.contracts import (
    DepositSlug,
    MainTexPath,
    NonEmptyIdentifier,
    ProviderName,
)
from procurement_mcp.runtime import AppContext, finish_sync
from procurement.domain.acquisition.planning import ArtifactPlanSummary
from procurement.domain.acquisition.receipts import AcquisitionResult
from procurement.domain.materialization import SourceMaterializationResult
from procurement.operations.enrich import ArticleEnrichmentResult


def register_article_tools(server: MCPServer) -> None:
    """Register the five atomic single-leaf article tools."""

    @server.tool()
    async def article_fetch(
        id: NonEmptyIdentifier,
        ctx: Context[AppContext],
        provider: ProviderName = "arxiv",
        shelf: NonEmptyIdentifier | None = None,
        latex: bool = True,
        pdf: bool = True,
        html: bool = True,
        dry_run: bool = False,
    ) -> AcquisitionResult | ArtifactPlanSummary:
        """Fetch raw artifact bytes (--latex, --pdf, --html) into a shelf leaf, or preview plan with dry_run."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.article.fetch(
            id,
            provider=provider,
            shelf=shelf,
            latex=latex,
            pdf=pdf,
            html=html,
            dry_run=dry_run,
        )

    @server.tool()
    async def article_stage(
        inbox: DepositSlug,
        file: DepositSlug,
        ctx: Context[AppContext],
        slug: DepositSlug | None = None,
        shelf: NonEmptyIdentifier | None = None,
        cleanup: bool = False,
    ) -> AcquisitionResult:
        """Validate and stage one configured local inbox file into a shelf leaf, optionally cleaning up after SHA-256 verification."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.article.stage(
            file,
            inbox=inbox,
            shelf=shelf,
            slug=slug,
            cleanup=cleanup,
        )

    @server.tool()
    async def article_inspect(
        shelf: NonEmptyIdentifier,
        slug: DepositSlug,
        ctx: Context[AppContext],
        include_front_matter: bool = True,
    ) -> dict[str, Any]:
        """Strictly read-only structural inspection of one shelf leaf (hashes, forms, front-matter lines, candidate IDs, warnings)."""
        api = ctx.request_context.lifespan_context.application.api
        result = await finish_sync(
            api.article.inspect,
            shelf=shelf,
            slug=slug,
            include_front_matter=include_front_matter,
        )
        return result.as_dict(include_front_matter=include_front_matter)

    @server.tool()
    async def article_enrich(
        shelf: NonEmptyIdentifier,
        slug: DepositSlug,
        ctx: Context[AppContext],
        doi: NonEmptyIdentifier | None = None,
        curated: dict[str, Any] | None = None,
        fallback_sources: list[ProviderName] | None = None,
        force: bool = False,
    ) -> ArticleEnrichmentResult:
        """Persist exact-ID API metadata (by confirmed DOI or receipt identity) or curated metadata sidecar inside one shelf leaf."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.article.enrich(
            shelf,
            slug,
            doi=doi,
            curated=curated,
            fallback_sources=tuple(fallback_sources) if fallback_sources is not None else None,
            force=force,
        )

    @server.tool()
    async def article_materialize(
        shelf: NonEmptyIdentifier,
        slug: DepositSlug,
        ctx: Context[AppContext],
        force: bool = False,
        strict_latex: bool = False,
        main_tex: MainTexPath | None = None,
    ) -> SourceMaterializationResult:
        """Offline local materialization: unpack LaTeX if present, validate forms, consume persisted metadata sidecars, and publish article.json."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.article.materialize(
            shelf,
            slug,
            force=force,
            strict_latex=strict_latex,
            main_tex=main_tex,
        )
