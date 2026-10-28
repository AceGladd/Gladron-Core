"""Gladron MCP ping server for testing stdio MCP transport and tool execution."""

from __future__ import annotations

try:
    from mcp.server.fastmcp import FastMCP as _ServerClass
except (ImportError, ModuleNotFoundError):
    from mcp.server.mcpserver import MCPServer as _ServerClass

mcp = _ServerClass("gladron-ping")


@mcp.tool()
def ping(message: str = "hello") -> str:
    """Return pong with the given message."""
    return f"pong:{message}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
