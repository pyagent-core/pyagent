"""MCP tool gateway — explicit STUB (plan §15.2).

No MCP server is pinned and no tool authorization is configured, so
the gateway never authorizes a tool call and connects to no server.
Tool discovery and tool authorization stay separate: listing tools is
allowed (and empty); authorizing or calling one is not.
"""

from __future__ import annotations

from typing import NoReturn

from pyagent_swarm.contracts import MCP_UNSUPPORTED, UnsupportedCapabilityError

__all__ = ["MCPGateway"]


class MCPGateway:
    """Tool gateway for one tenant. Constructing it connects to no server."""

    def __init__(self, tenant: str) -> None:
        self.tenant = tenant

    def authorize_tool_call(
        self, task_id: str, tool_name: str, arguments: dict | None = None
    ) -> dict:
        """Refuse authorization: no MCP server is pinned.

        This never authorizes blindly — an unconfigured gateway denies
        every tool call.
        """
        return {
            "authorized": False,
            "reason": (
                "MCP_UNSUPPORTED — no MCP server pinned and tool "
                "authorization is not configured"
            ),
            "diagnostic": MCP_UNSUPPORTED,
        }

    def list_tools(self) -> list[str]:
        """No tools are exposed: discovery without authorization is empty."""
        return []

    def call_tool(
        self, task_id: str, tool_name: str, arguments: dict | None = None
    ) -> NoReturn:
        """Refuse the tool call: no MCP server is pinned."""
        raise UnsupportedCapabilityError(
            diagnostic_code=MCP_UNSUPPORTED,
            capability="tool_call",
            message="MCP tool calls are not enabled — no MCP server pinned",
        )
