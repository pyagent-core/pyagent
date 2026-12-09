"""External integrations: A2A remote delegation and MCP tool gateway."""

from __future__ import annotations

from .a2a import RemoteAgentClient
from .mcp import MCPGateway

__all__ = ["MCPGateway", "RemoteAgentClient"]
