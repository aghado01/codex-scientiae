"""Shelf status, recursive inventory build, flat-PDF scan, and enrichment MCP tools."""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from procurement_mcp.contracts import NonEmptyIdentifier, ProviderName
from procurement_mcp.runtime import AppContext, finish_sync
from procurement.operations.pdf_catalog import PdfEnrichResult, PdfScanResult


def register_inventory_tools(server: MCPServer) -> None:
    """Register the four atomic shelf & recursive inventory.jsonl tools."""

    @server.tool()
    async def inventory_status(
        shelf: NonEmptyIdentifier,
        ctx: Context[AppContext],
    ) -> dict[str, Any]:
        """Inspect shelf membership (article.json leaves, child inventories, foreign inventories, flat PDFs) without writing."""
        api = ctx.request_context.lifespan_context.application.api
        snapshot = await finish_sync(api.inventory.status, shelf)
        return snapshot.as_dict()

    @server.tool()
    async def inventory_build(
        shelf: NonEmptyIdentifier,
        ctx: Context[AppContext],
        recursive: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Pure local bottom-up inventory.jsonl builder across direct leaves and owned child inventories (never clobbers foreign inventories)."""
        api = ctx.request_context.lifespan_context.application.api
        result = await finish_sync(
            api.inventory.build,
            shelf,
            recursive=recursive,
            force=force,
        )
        return result.as_dict()

    @server.tool()
    async def inventory_scan(
        shelf: NonEmptyIdentifier,
        ctx: Context[AppContext],
        recursive: bool = False,
        force: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> PdfScanResult:
        """Incrementally scan flat PDFs on a shelf against durable curation.jsonl, returning paginated unresolved summaries."""
        api = ctx.request_context.lifespan_context.application.api
        return await finish_sync(
            api.inventory.scan,
            shelf,
            recursive=recursive,
            force=force,
            offset=offset,
            limit=limit,
        )

    @server.tool()
    async def inventory_enrich(
        shelf: NonEmptyIdentifier,
        slug: NonEmptyIdentifier,
        ctx: Context[AppContext],
        doi: NonEmptyIdentifier | None = None,
        curated: dict[str, Any] | None = None,
        fallback_sources: list[ProviderName] | None = None,
    ) -> PdfEnrichResult:
        """Persist confirmed DOI or curated metadata into durable curation.jsonl for one flat PDF and refresh inventory.jsonl."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.inventory.enrich(
            shelf,
            slug,
            doi=doi,
            curated=curated,
            fallback_sources=tuple(fallback_sources) if fallback_sources is not None else None,
        )
