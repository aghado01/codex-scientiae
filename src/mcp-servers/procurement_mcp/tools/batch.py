"""Sequential background batch procure MCP tools."""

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
from procurement.domain.acquisition.planning import ArtifactKind
from procurement.domain.batch import BatchJobStatus, BatchProcureRequest


def register_batch_tools(server: MCPServer) -> None:
    """Register timeout-safe sequential batch procurement tools."""

    @server.tool()
    async def start_batch_procure(
        catalog: NonEmptyIdentifier,
        identifiers: BatchIdentifierList,
        ctx: Context[AppContext],
        provider: ProviderName = "arxiv",
        artifacts: list[ArtifactKind] | None = None,
        rebuild_inventory: bool = True,
        continue_on_rate_limit: bool = False,
    ) -> BatchJobStatus:
        """Start one sequential background batch procure into a catalog destination and return its job handle."""

        manager = ctx.request_context.lifespan_context.batches
        return await manager.start(
            BatchProcureRequest(
                catalog=catalog,
                identifiers=tuple(identifiers),
                provider=provider,
                artifacts=tuple(artifacts) if artifacts is not None else ("source", "pdf", "html"),
                rebuild_inventory=rebuild_inventory,
                continue_on_rate_limit=continue_on_rate_limit,
            )
        )

    @server.tool()
    async def get_batch_procure_status(
        batch_id: NonEmptyIdentifier,
        ctx: Context[AppContext],
        wait_seconds: BatchWaitSeconds = 20.0,
    ) -> BatchJobStatus:
        """Poll one batch procure job, optionally waiting up to wait_seconds for completion."""

        manager = ctx.request_context.lifespan_context.batches
        return await manager.status(batch_id, wait_seconds=wait_seconds)

    @server.tool()
    async def cancel_batch_procure(
        batch_id: NonEmptyIdentifier,
        ctx: Context[AppContext],
    ) -> BatchJobStatus:
        """Request cooperative cancellation of one running batch procure after its current item settles."""

        manager = ctx.request_context.lifespan_context.batches
        return await manager.cancel(batch_id)
