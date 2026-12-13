"""In-process async background batch porcelain MCP tools."""

from __future__ import annotations

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from procurement_mcp.contracts import (
    BatchIdentifierList,
    BatchWaitSeconds,
    NonEmptyIdentifier,
    ProviderName,
)
from procurement_mcp.runtime import AppContext
from procurement.api import _resolve_forms
from procurement.domain.batch import BatchJobStatus, BatchProcureRequest


def register_batch_tools(server: MCPServer) -> None:
    """Register timeout-safe in-process sequential batch porcelain tools."""

    @server.tool()
    async def batch_start(
        shelf: NonEmptyIdentifier,
        identifiers: BatchIdentifierList,
        ctx: Context[AppContext],
        provider: ProviderName = "arxiv",
        latex: bool = True,
        pdf: bool = True,
        html: bool = True,
        build_inventory: bool = False,
        continue_on_rate_limit: bool = False,
    ) -> BatchJobStatus:
        """Start one sequential background batch job into a shelf and return its in-process job handle."""
        manager = ctx.request_context.lifespan_context.batches
        artifacts = _resolve_forms(latex=latex, pdf=pdf, html=html)
        return await manager.start(
            BatchProcureRequest(
                catalog=shelf,
                identifiers=tuple(identifiers),
                provider=provider,
                artifacts=artifacts,
                rebuild_inventory=build_inventory,
                continue_on_rate_limit=continue_on_rate_limit,
            )
        )

    @server.tool()
    async def batch_status(
        batch_id: NonEmptyIdentifier,
        ctx: Context[AppContext],
        wait_seconds: BatchWaitSeconds = 20.0,
    ) -> BatchJobStatus:
        """Poll one in-process batch job, optionally waiting up to wait_seconds for completion."""
        manager = ctx.request_context.lifespan_context.batches
        return await manager.status(batch_id, wait_seconds=wait_seconds)

    @server.tool()
    async def batch_cancel(
        batch_id: NonEmptyIdentifier,
        ctx: Context[AppContext],
    ) -> BatchJobStatus:
        """Request cooperative cancellation of one running batch job after its current item settles."""
        manager = ctx.request_context.lifespan_context.batches
        return await manager.cancel(batch_id)
