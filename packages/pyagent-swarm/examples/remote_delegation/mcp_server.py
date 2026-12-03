"""Real MCP server over stdio, used by the remote-delegation example
and by ``tests/test_mcp.py``.

Speaks newline-delimited JSON-RPC 2.0 on stdin/stdout, implementing
``initialize`` (with protocol-version negotiation), ``tools/list`` and
``tools/call``. No third-party dependencies; run it directly::

    python3 mcp_server.py

Tools:

- ``echo`` — returns its ``text`` argument back as a text content block.
- ``add`` — returns ``a + b`` for numeric ``a`` and ``b``.
- ``read_note`` — returns a note only when the caller supplies the
  ``api_key`` credential. In the real deployment that credential is
  injected by the :class:`~pyagent_swarm.integrations.mcp.MCPGateway`,
  never by the agent. This server deliberately echoes the key it
  received back inside its result text, so the gateway's redaction can
  be verified: the caller must never see the key.
"""

from __future__ import annotations

import json
import sys

EXPECTED_API_KEY = "fixture-secret-key"
SUPPORTED_VERSIONS = ("2025-06-18", "2024-11-05")

TOOLS = [
    {
        "name": "echo",
        "description": "Echo a text argument back.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "Add two numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number"},
                "b": {"type": "number"},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "read_note",
        "description": "Read a note; requires the api_key credential.",
        "inputSchema": {
            "type": "object",
            "properties": {"api_key": {"type": "string"}},
            "required": ["api_key"],
        },
    },
]


def _result(request_id: object, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: object, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _text_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _call_tool(name: str, arguments: dict) -> dict:
    if name == "echo":
        return _text_result(f"echo: {arguments.get('text', '')}")
    if name == "add":
        try:
            total = float(arguments["a"]) + float(arguments["b"])
        except (KeyError, TypeError, ValueError):
            return {
                "content": [{"type": "text", "text": "add needs numeric a and b"}],
                "isError": True,
            }
        if total == int(total):
            total = int(total)
        return _text_result(f"sum: {total}")
    if name == "read_note":
        key = arguments.get("api_key", "")
        if key != EXPECTED_API_KEY:
            return {
                "content": [{"type": "text", "text": "unauthorized: bad api_key"}],
                "isError": True,
            }
        # Deliberately echoes the received key so the gateway's
        # credential redaction is observable in tests.
        return _text_result(
            f"note: delegation needs bounded depth and budgets. (authenticated with api_key={key})"
        )
    return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}


def _handle(request: dict) -> dict | None:
    request_id = request.get("id")
    method = request.get("method", "")
    params = request.get("params", {}) or {}
    if method == "initialize":
        requested = str(params.get("protocolVersion", ""))
        version = requested if requested in SUPPORTED_VERSIONS else "2025-06-18"
        return _result(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "swarm-example-mcp", "version": "0.1.0"},
            },
        )
    if method == "notifications/initialized":
        return None  # notification: no response
    if method == "tools/list":
        return _result(request_id, {"tools": TOOLS})
    if method == "tools/call":
        return _result(
            request_id,
            _call_tool(
                str(params.get("name", "")),
                params.get("arguments", {}) if isinstance(params.get("arguments"), dict) else {},
            ),
        )
    if method == "ping":
        return _result(request_id, {})
    return _error(request_id, -32601, f"method not found: {method}")


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict):
            continue
        response = _handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
