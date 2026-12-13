"""Ordered 19-tool procurement MCP registration."""

from __future__ import annotations

from mcp.server import MCPServer

from procurement_mcp.tools.article import register_article_tools
from procurement_mcp.tools.batch import register_batch_tools
from procurement_mcp.tools.info import register_info_tools
from procurement_mcp.tools.inventory import register_inventory_tools
from procurement_mcp.tools.query import register_query_tools


def register_tools(server: MCPServer) -> None:
    """Register the complete 19-tool procurement surface in deterministic order."""

    register_query_tools(server)
    register_article_tools(server)
    register_inventory_tools(server)
    register_info_tools(server)
    register_batch_tools(server)
