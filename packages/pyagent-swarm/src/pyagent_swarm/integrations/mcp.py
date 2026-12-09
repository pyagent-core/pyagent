"""MCP tool gateway — real JSON-RPC client over the stdio transport (plan §15.2).

Standard library only (``subprocess`` + newline-delimited JSON-RPC
over the server process's stdin/stdout). The preferred MCP protocol
version is ``2025-06-18``; the client negotiates it during
``initialize`` and accepts only a version in
``SUPPORTED_MCP_VERSIONS`` — anything else is an explicit
:class:`MCPVersionMismatchError`, never a silent fallback.

What is implemented here:

- ``initialize`` with protocol-version negotiation, then
  ``notifications/initialized``.
- ``tools/list`` (tool *discovery*) and ``tools/call`` (tool
  *execution*). Discovery and authorization are separate: listing
  tools never authorizes calling one.
- Task-bound authorization: every tool call is checked against the
  current task, the allowed-tool set for that task, and the gateway
  lease *before* dispatch. An unconfigured gateway denies every call
  (``MCP_UNSUPPORTED``); a configured gateway denies by default and
  authorizes only tools explicitly allowed for the task.
- Credential brokerage: credentials are held by the gateway and
  injected per call into the arguments the server receives. The agent
  (the caller) never sees them: injected values are never returned in
  a result, and any credential value that appears in a server response
  is redacted before the result reaches the caller.
- Enforcement-boundary reporting: every authorization report states
  the boundary that applies (``local managed execution`` — the gateway
  authorizes and brokers — while the tool itself executes in the
  external MCP server process) and exactly what was or was not
  authorized and why.

A gateway constructed without a server ``command`` is unconfigured:
:meth:`MCPGateway.list_tools` returns ``[]``,
:meth:`MCPGateway.authorize_tool_call` denies with ``MCP_UNSUPPORTED``,
and :meth:`MCPGateway.call_tool` raises ``UnsupportedCapabilityError``,
exactly as the Phase 1 stub did — constructing a gateway starts no
process and connects to no server.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import datetime

from pyagent_swarm.contracts import (
    MCP_UNSUPPORTED,
    AdmissionError,
    UnsupportedCapabilityError,
    utcnow,
)

__all__ = [
    "MCP_ENFORCEMENT_BOUNDARY",
    "MCP_PROTOCOL_VERSION",
    "SUPPORTED_MCP_VERSIONS",
    "MCPError",
    "MCPGateway",
    "MCPVersionMismatchError",
]

#: Preferred (and pinned) MCP protocol version; negotiation accepts
#: only versions in SUPPORTED_MCP_VERSIONS.
MCP_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_MCP_VERSIONS: tuple[str, ...] = ("2025-06-18", "2024-11-05")

#: The boundary the gateway reports on every authorization decision.
MCP_ENFORCEMENT_BOUNDARY = "local managed execution"


class MCPError(Exception):
    """Base error for MCP transport / protocol failures."""


class MCPVersionMismatchError(MCPError):
    """The server speaks an MCP version this gateway does not support."""

    def __init__(self, remote_version: str, supported: tuple[str, ...]) -> None:
        self.remote_version = remote_version
        self.supported = supported
        super().__init__(
            f"MCP version mismatch: server speaks {remote_version!r}, "
            f"supported versions are {list(supported)}"
        )


def _is_expired(lease_expiry: datetime | None) -> bool:
    return lease_expiry is not None and utcnow() >= lease_expiry


class MCPGateway:
    """Tool gateway for one tenant, brokering one MCP stdio server.

    ``command`` is the argv used to spawn the server (e.g.
    ``[sys.executable, "mcp_server.py"]``). ``allowed_tools`` is the
    authorization policy: either a set of tool names allowed for every
    task, or a mapping of ``task_id -> set of tool names`` allowed for
    that task. ``credentials`` maps a tool name to the credential fields
    the gateway injects into that tool's calls; they are never exposed
    to the caller. ``lease_expiry`` bounds the gateway's authority:
    once it passes, every call is refused.
    """

    enforcement_boundary: str = MCP_ENFORCEMENT_BOUNDARY

    def __init__(
        self,
        tenant: str,
        command: list[str] | None = None,
        args: list[str] | None = None,
        allowed_tools: set[str] | frozenset[str] | dict[str, set[str]] | None = None,
        credentials: dict[str, dict[str, Any]] | None = None,
        lease_expiry: datetime | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.tenant = tenant
        self.command = list(command) if command is not None else None
        if args:
            if self.command is None:
                self.command = [sys.executable, *args]
            else:
                self.command = [*self.command, *args]
        self.allowed_tools = allowed_tools
        # Credentials are held only here, in the gateway. No accessor
        # returns them, and call results are scrubbed of their values.
        self._credentials: dict[str, dict[str, Any]] = {
            tool: dict(fields) for tool, fields in (credentials or {}).items()
        }
        self.lease_expiry = lease_expiry
        self.timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._responses: queue.Queue[dict[str, Any]] = queue.Queue()
        self._request_id = 0
        self._lock = threading.Lock()
        self._discovered: list[dict[str, Any]] = []
        self.negotiated_version: str | None = None
        self.server_info: dict[str, Any] = {}
        self.last_authorization: dict[str, Any] | None = None

    # -- configuration --------------------------------------------------

    @property
    def is_configured(self) -> bool:
        """True when a server command was supplied."""
        return self.command is not None

    @property
    def is_connected(self) -> bool:
        """True when the server process is running and initialized."""
        return self._proc is not None and self._proc.poll() is None

    # -- lifecycle -------------------------------------------------------

    def start(self) -> MCPGateway:
        """Spawn the server, initialize, and discover its tools.

        No-op when already connected. Raises :class:`MCPError` when
        unconfigured or when the server fails to start or negotiate.
        """
        if not self.is_configured or self.command is None:
            raise UnsupportedCapabilityError(
                diagnostic_code=MCP_UNSUPPORTED,
                capability="tool_call",
                message="MCP tool calls are not enabled — no MCP server pinned",
            )
        if self.is_connected:
            return self
        # Command is caller-supplied by design (the deployment picks its server).
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._reader_thread = threading.Thread(
            target=self._reader_loop, name="pyagent-swarm-mcp-reader", daemon=True
        )
        self._reader_thread.start()
        try:
            self._initialize()
            self._refresh_tools()
        except Exception:
            self.close()
            raise
        return self

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                self._responses.put(message)

    def close(self) -> None:
        """Terminate the server process (idempotent)."""
        proc = self._proc
        self._proc = None
        self.negotiated_version = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (BrokenPipeError, ValueError):
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def __enter__(self) -> MCPGateway:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- JSON-RPC over stdio ----------------------------------------------

    def _initialize(self) -> dict[str, Any]:
        result = self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pyagent-swarm", "version": "0.1.0"},
            },
        )
        version = str(result.get("protocolVersion", ""))
        if version not in SUPPORTED_MCP_VERSIONS:
            raise MCPVersionMismatchError(version or "<missing>", SUPPORTED_MCP_VERSIONS)
        self.negotiated_version = version
        info = result.get("serverInfo")
        self.server_info = dict(info) if isinstance(info, dict) else {}
        self._notify("notifications/initialized", {})
        return result

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise MCPError("MCP server is not running")
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        try:
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            raise MCPError(f"failed to write to MCP server: {exc}") from exc

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise MCPError("MCP server is not running")
        with self._lock:
            self._request_id += 1
            request_id = self._request_id
            message = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
            try:
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, ValueError) as exc:
                raise MCPError(f"failed to write to MCP server: {exc}") from exc
            deadline = time.monotonic() + self.timeout
            pending: list[dict[str, Any]] = []
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MCPError(f"timed out waiting for MCP response to {method!r}")
                try:
                    candidate = self._responses.get(timeout=remaining)
                except queue.Empty:
                    raise MCPError(f"timed out waiting for MCP response to {method!r}") from None
                if candidate.get("id") == request_id:
                    for held in pending:
                        self._responses.put(held)
                    error = candidate.get("error")
                    if isinstance(error, dict):
                        raise MCPError(
                            self._scrub(
                                f"MCP error {error.get('code')}: {error.get('message', '')}"
                            )
                        )
                    result = candidate.get("result")
                    if not isinstance(result, dict):
                        raise MCPError(self._scrub(f"unexpected MCP result: {candidate!r}"))
                    return result
                # A notification or a response to another request: hold
                # it for the next waiter instead of dropping it.
                pending.append(candidate)

    def _refresh_tools(self) -> list[dict[str, Any]]:
        result = self._request("tools/list", {})
        tools = result.get("tools")
        self._discovered = (
            [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []
        )
        return self._discovered

    # -- discovery vs authorization ---------------------------------------

    def list_tools(self) -> list[str]:
        """Discover tools (no authorization implied).

        Returns ``[]`` when unconfigured. When configured, connects
        (if needed) and returns the discovered tool names — including
        tools this task is *not* authorized to call. Discovery is
        separate from authorization by design (§15.2).
        """
        if not self.is_configured:
            return []
        if not self.is_connected:
            self.start()
        return [str(t.get("name", "")) for t in self._discovered if t.get("name")]

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Discovered tool descriptors (name + input schema), if any."""
        if not self.is_configured:
            return []
        if not self.is_connected:
            self.start()
        return [dict(t) for t in self._discovered]

    def _allowed_for_task(self, task_id: str, tool_name: str) -> bool:
        if self.allowed_tools is None:
            return False
        if isinstance(self.allowed_tools, dict):
            return tool_name in self.allowed_tools.get(task_id, set())
        return tool_name in self.allowed_tools

    def authorize_tool_call(
        self, task_id: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Check a tool call against task, policy, and lease — no dispatch.

        Returns a report dict with ``authorized``, ``reason``,
        ``diagnostic``, ``enforcement_boundary``, ``tool`` and
        ``task_id``. The report is also stored as
        :attr:`last_authorization`. This method never starts a tool.
        """
        del arguments  # authorization does not depend on argument values
        report: dict[str, Any] = {
            "authorized": False,
            "reason": "",
            "diagnostic": None,
            "enforcement_boundary": self.enforcement_boundary,
            "tool_execution": "external MCP server process "
            "(brokered credentials, gateway-authorized)",
            "tool": tool_name,
            "task_id": task_id,
            "tenant": self.tenant,
        }
        if not self.is_configured:
            report["reason"] = (
                "MCP_UNSUPPORTED — no MCP server pinned and tool authorization is not configured"
            )
            report["diagnostic"] = MCP_UNSUPPORTED
        elif _is_expired(self.lease_expiry):
            expiry = self.lease_expiry
            assert expiry is not None  # narrowed by _is_expired
            report["reason"] = (
                f"gateway lease expired at {expiry.isoformat()}; "
                "tool calls are refused until the lease is renewed"
            )
            report["diagnostic"] = "lease_expired"
        elif not task_id:
            report["reason"] = "tool call refused: no task id supplied"
            report["diagnostic"] = "missing_task"
        else:
            if not self.is_connected:
                self.start()
            discovered = {str(t.get("name", "")) for t in self._discovered}
            if tool_name not in discovered:
                report["reason"] = (
                    f"tool {tool_name!r} is not offered by the MCP server "
                    f"(discovered: {sorted(discovered)})"
                )
                report["diagnostic"] = "unknown_tool"
            elif not self._allowed_for_task(task_id, tool_name):
                report["reason"] = (
                    f"tool {tool_name!r} is not authorized for task "
                    f"{task_id!r}: discovery is not authorization"
                )
                report["diagnostic"] = "tool_not_authorized_for_task"
            else:
                report["authorized"] = True
                report["reason"] = (
                    f"tool {tool_name!r} authorized for task {task_id!r} "
                    f"under {self.enforcement_boundary}"
                )
                report["diagnostic"] = None
        self.last_authorization = report
        return report

    # -- execution ---------------------------------------------------------

    def _scrub(self, value: Any) -> Any:
        """Redact any credential value from a result before returning it."""
        secrets = {
            str(v)
            for fields in self._credentials.values()
            for v in fields.values()
            if isinstance(v, str) and v
        }
        if isinstance(value, dict):
            return {self._scrub(k): self._scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._scrub(v) for v in value]
        if isinstance(value, str) and value in secrets:
            return "[redacted]"
        if isinstance(value, str):
            # Longest first, so a secret containing another is removed whole.
            for secret in sorted(secrets, key=len, reverse=True):
                if secret in value:
                    value = value.replace(secret, "[redacted]")
            return value
        return value

    def call_tool(
        self, task_id: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Authorize, then call a tool — credentials brokered, never handed over.

        Raises :class:`UnsupportedCapabilityError` when unconfigured and
        :class:`AdmissionError` when the call is not authorized (the
        error message carries the full boundary report). On success
        returns the server's result with any credential value redacted.
        The injected credentials themselves are merged into the
        arguments the *server* receives; the caller never sees them.
        """
        if not self.is_configured:
            raise UnsupportedCapabilityError(
                diagnostic_code=MCP_UNSUPPORTED,
                capability="tool_call",
                message="MCP tool calls are not enabled — no MCP server pinned",
            )
        report = self.authorize_tool_call(task_id, tool_name, arguments)
        if not report["authorized"]:
            raise AdmissionError(
                f"tool call refused under {report['enforcement_boundary']}: "
                f"{report['reason']} (diagnostic={report['diagnostic']})"
            )
        server_arguments = dict(arguments or {})
        # Credential brokerage: gateway-held fields win over anything
        # the caller supplied under the same key, and are only ever
        # sent to the server, never returned to the caller.
        injected = self._credentials.get(tool_name, {})
        server_arguments.update(injected)
        result = self._request("tools/call", {"name": tool_name, "arguments": server_arguments})
        scrubbed = self._scrub(result)
        if not isinstance(scrubbed, dict):
            raise MCPError(f"unexpected MCP result for {tool_name!r}: {scrubbed!r}")
        return scrubbed
