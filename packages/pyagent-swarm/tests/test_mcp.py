"""Tests for the real MCP gateway (plan §15.2, §17 Phase 5).

Every test runs against a REAL MCP server speaking the protocol over
stdio — ``examples/remote_delegation/mcp_server.py`` spawned as a
subprocess — never a mocked method or a fake client.
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

from pyagent_swarm.contracts import AdmissionError, utcnow
from pyagent_swarm.integrations.mcp import (
    MCPGateway,
    MCPVersionMismatchError,
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "remote_delegation"
MCP_SERVER = EXAMPLES / "mcp_server.py"
SECRET_KEY = "fixture-secret-key"


@pytest.fixture
def gateway():
    """A gateway connected to the real example MCP server."""
    gw = MCPGateway(
        tenant="tenant-1",
        command=[sys.executable, str(MCP_SERVER)],
        allowed_tools={
            "task-1": {"echo", "add", "read_note"},
            "task-2": {"echo"},
        },
        credentials={"read_note": {"api_key": SECRET_KEY}},
    )
    yield gw
    gw.close()


def test_initialize_negotiates_protocol_version(gateway):
    gateway.start()
    assert gateway.negotiated_version == "2025-06-18"
    assert gateway.server_info.get("name") == "swarm-example-mcp"
    assert gateway.is_connected


def test_tools_list_discovers_tools(gateway):
    tools = gateway.list_tools()
    assert tools == ["echo", "add", "read_note"]
    schemas = gateway.tool_schemas()
    assert {t["name"] for t in schemas} == {"echo", "add", "read_note"}


def test_discovery_is_not_authorization(gateway):
    # read_note is discovered for everyone, but task-2 may not call it.
    assert "read_note" in gateway.list_tools()
    report = gateway.authorize_tool_call("task-2", "read_note", {})
    assert report["authorized"] is False
    assert report["diagnostic"] == "tool_not_authorized_for_task"


def test_authorized_tool_call_succeeds(gateway):
    echo = gateway.call_tool("task-1", "echo", {"text": "hello"})
    assert echo["content"][0]["text"] == "echo: hello"
    assert echo["isError"] is False
    total = gateway.call_tool("task-1", "add", {"a": 2, "b": 3})
    assert total["content"][0]["text"] == "sum: 5"


def test_authorize_reports_boundary(gateway):
    report = gateway.authorize_tool_call("task-1", "echo", {"text": "hi"})
    assert report["authorized"] is True
    assert report["enforcement_boundary"] == "local managed execution"
    assert report["tool"] == "echo"
    assert report["task_id"] == "task-1"
    assert gateway.last_authorization == report


def test_unauthorized_tool_call_refused_with_boundary(gateway):
    report = gateway.authorize_tool_call("task-2", "add", {"a": 1, "b": 2})
    assert report["authorized"] is False
    assert report["enforcement_boundary"] == "local managed execution"
    with pytest.raises(AdmissionError) as excinfo:
        gateway.call_tool("task-2", "add", {"a": 1, "b": 2})
    assert "local managed execution" in str(excinfo.value)
    assert "not authorized" in str(excinfo.value)


def test_unknown_tool_refused(gateway):
    report = gateway.authorize_tool_call("task-1", "delete_everything", {})
    assert report["authorized"] is False
    assert report["diagnostic"] == "unknown_tool"
    with pytest.raises(AdmissionError):
        gateway.call_tool("task-1", "delete_everything", {})


def test_credentials_brokered_but_never_exposed(gateway):
    # The caller supplies no credential; the gateway injects it and
    # the server accepts the call (proving injection happened), while
    # the result the caller receives has the key redacted.
    result = gateway.call_tool("task-1", "read_note", {})
    assert result["content"][0]["text"].startswith("note: delegation needs")
    assert "[redacted]" in result["content"][0]["text"]
    assert SECRET_KEY not in str(result)
    assert SECRET_KEY not in str(gateway.authorize_tool_call("task-1", "read_note"))
    assert SECRET_KEY not in str(gateway.list_tools())
    assert SECRET_KEY not in str(gateway.tool_schemas())


def test_expired_lease_refuses_every_call(gateway):
    expired = MCPGateway(
        tenant="tenant-1",
        command=[sys.executable, str(MCP_SERVER)],
        allowed_tools={"task-1": {"echo"}},
        lease_expiry=utcnow() - timedelta(seconds=1),
    )
    try:
        report = expired.authorize_tool_call("task-1", "echo", {"text": "hi"})
        assert report["authorized"] is False
        assert report["diagnostic"] == "lease_expired"
        with pytest.raises(AdmissionError):
            expired.call_tool("task-1", "echo", {"text": "hi"})
    finally:
        expired.close()


def test_version_mismatch_is_explicit_error(tmp_path):
    server_script = tmp_path / "old_server.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req['id'],\n"
        "            'result': {'protocolVersion': '1999-01-01',\n"
        "            'capabilities': {}, 'serverInfo': {'name': 'old',\n"
        "            'version': '0'}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif req.get('method') == 'tools/list':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req['id'],\n"
        "            'result': {'tools': []}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
    )
    gw = MCPGateway(
        tenant="tenant-1",
        command=[sys.executable, str(server_script)],
        allowed_tools={"task-1": {"echo"}},
    )
    try:
        with pytest.raises(MCPVersionMismatchError) as excinfo:
            gw.start()
        assert "1999-01-01" in str(excinfo.value)
    finally:
        gw.close()


def test_gateway_close_is_idempotent(gateway):
    gateway.start()
    gateway.close()
    gateway.close()
    assert gateway.is_connected is False
