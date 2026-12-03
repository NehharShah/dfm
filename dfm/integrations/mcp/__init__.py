"""MCP: opt-in stdio tool servers for one local runtime (issue #27)."""

from dfm.integrations.mcp.client import McpClient, McpError, ToolSpec, validate_tool
from dfm.integrations.mcp.registry import MCPRegistry

__all__ = ["MCPRegistry", "McpClient", "McpError", "ToolSpec", "validate_tool"]
