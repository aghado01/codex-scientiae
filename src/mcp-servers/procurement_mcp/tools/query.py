"""Read-only remote scholarly query MCP tools."""

from __future__ import annotations

from datetime import date

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from procurement_mcp.contracts import (
    NonEmptyIdentifier,
    ProviderName,
    RelatedLimit,
    SearchLimit,
    StartOffset,
)
from procurement_mcp.runtime import AppContext
from procurement.domain.discovery import RelatedResponse, ResolveResponse, SearchResponse
from procurement.domain.works import WorkRecord


def register_query_tools(server: MCPServer) -> None:
    """Register the six read-only remote bibliographic query tools."""

    @server.tool()
    async def query_search(
        query: NonEmptyIdentifier,
        ctx: Context[AppContext],
        provider: ProviderName = "all",
        start: StartOffset = 0,
        limit: SearchLimit = 25,
        filters: list[NonEmptyIdentifier] | None = None,
        categories: list[NonEmptyIdentifier] | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        resource_type: NonEmptyIdentifier | None = None,
        sort: NonEmptyIdentifier | None = None,
    ) -> SearchResponse:
        """Search scholarly indexes (OpenAlex, Semantic Scholar, arXiv, Zenodo) by keywords and filters."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.query.search(
            query,
            provider=provider,
            start=start,
            limit=limit,
            filters=tuple(filters or ()),
            categories=tuple(categories or ()),
            date_from=date_from,
            date_to=date_to,
            resource_type=resource_type,
            sort=sort,
        )

    @server.tool()
    async def query_lookup(
        id: NonEmptyIdentifier,
        ctx: Context[AppContext],
        provider: ProviderName = "openalex",
    ) -> WorkRecord:
        """Fetch one normalized article record by exact identifier (DOI, arXiv ID, OpenAlex/S2/Zenodo ID)."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.query.lookup(id, provider=provider)

    @server.tool()
    async def query_identify(
        ref: NonEmptyIdentifier,
        ctx: Context[AppContext],
        provider: ProviderName = "openalex",
    ) -> ResolveResponse:
        """Match a loose title, citation string, or pasted reference to ranked candidate articles and canonical IDs."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.query.identify(ref, provider=provider)

    @server.tool()
    async def query_cited_by(
        id: NonEmptyIdentifier,
        ctx: Context[AppContext],
        provider: ProviderName | None = None,
        limit: RelatedLimit = 25,
    ) -> RelatedResponse:
        """List articles that cite the given article (incoming citations; OpenAlex or Semantic Scholar)."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.query.cited_by(id, provider=provider, limit=limit)

    @server.tool()
    async def query_references(
        id: NonEmptyIdentifier,
        ctx: Context[AppContext],
        provider: ProviderName | None = None,
        limit: RelatedLimit = 25,
    ) -> RelatedResponse:
        """List articles cited by the given article (outgoing bibliography; OpenAlex or Semantic Scholar)."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.query.references(id, provider=provider, limit=limit)

    @server.tool()
    async def query_similar(
        id: NonEmptyIdentifier,
        ctx: Context[AppContext],
        provider: ProviderName = "semanticscholar",
        limit: RelatedLimit = 25,
    ) -> RelatedResponse:
        """List semantically similar articles (neural recommendations; Semantic Scholar)."""
        api = ctx.request_context.lifespan_context.application.api
        return await api.query.similar(id, provider=provider, limit=limit)
