"""Workspace introspection MCP tool."""

from __future__ import annotations

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from procurement_mcp.runtime import AppContext
from procurement.api import WorkspaceInfo


def register_info_tools(server: MCPServer) -> None:
    """Register the single read-only workspace introspection tool."""

    @server.tool()
    async def procurement_info(ctx: Context[AppContext]) -> WorkspaceInfo:
        """Return configured providers (roles & capabilities), logical shelves, and local inboxes."""
        api = ctx.request_context.lifespan_context.application.api
        return api.info()
