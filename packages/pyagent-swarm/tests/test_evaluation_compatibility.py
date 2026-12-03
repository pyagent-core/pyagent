"""Phase 6 evaluation — compatibility suite (plan §17).

Store equivalence (SQLite vs Postgres), mixed native / Deep Agents
dispatch in one run, and version-mismatch behaviour on both
federation transports (A2A 0.3.0 pin, MCP 2025-06-18 negotiation).
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from test_evaluation_conformance import run_recursive_research

from pyagent_swarm.contracts import AgentDefinition, RunLimits, TaskState
from pyagent_swarm.integrations.a2a import (
    A2AServer,
    A2AVersionMismatchError,
    AgentCard,
    RemoteAgentClient,
)
from pyagent_swarm.integrations.mcp import MCPGateway, MCPVersionMismatchError
from pyagent_swarm.runtime import SwarmRuntime
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore

if TYPE_CHECKING:
    from pyagent_swarm.context import ChildContext
    from pyagent_swarm.contracts import Task

SECRET = "fixture-shared-secret"


def _receipt_totals(store, run_id: str) -> tuple[int, int, int]:
    """(tasks, receipts, settled tokens) for a run."""
    tasks = store.list_tasks(run_id)
    receipts = [r for t in tasks for r in store.get_receipts(t.id)]
    tokens = sum(r.input_tokens + r.output_tokens for r in receipts)
    return len(tasks), len(receipts), tokens


# ---------------------------------------------------------------------------
# Store equivalence
# ---------------------------------------------------------------------------


def test_compat_sqlite_and_postgres_record_the_same_run(tmp_path: Path):
    """The same workload leaves the same counts on SQLite and Postgres.

    Skipped cleanly when no live server is reachable.
    """
    pytest.importorskip("psycopg")
    from test_postgres_store import DSN

    from pyagent_swarm.postgres_store import PostgresRunStore

    try:
        pg_store = PostgresRunStore(DSN)
    except Exception as exc:
        pytest.skip(f"no live PostgreSQL server: {exc}")
    try:
        sqlite_store = SqliteRunStore(tmp_path / "runs.db")
        try:
            _, _, _, pg_run = run_recursive_research(pg_store)
            _, _, _, lite_run = run_recursive_research(sqlite_store)
            assert _receipt_totals(pg_store, pg_run) == _receipt_totals(
                sqlite_store, lite_run
            )
            assert _receipt_totals(pg_store, pg_run) == (3, 3, 0)
            # Attempts: one per task on both stores.
            pg_attempts = sum(
                len(pg_store.get_attempts(t.id))
                for t in pg_store.list_tasks(pg_run)
            )
            lite_attempts = sum(
                len(sqlite_store.get_attempts(t.id))
                for t in sqlite_store.list_tasks(lite_run)
            )
            assert pg_attempts == lite_attempts == 3
        finally:
            sqlite_store.close()
    finally:
        pg_store.close()


# ---------------------------------------------------------------------------
# Mixed native / Deep Agents dispatch
# ---------------------------------------------------------------------------


def test_compat_native_and_deepagents_mixed_dispatch():
    """One run: a native coordinator spawns a Deep Agents researcher; both succeed."""
    deepagents = pytest.importorskip("deepagents")
    assert deepagents.__version__ == "0.7.44"
    from langchain_core.language_models.fake_chat_models import (
        FakeMessagesListChatModel,
    )
    from langchain_core.messages import AIMessage

    from pyagent_swarm.backends import DeepAgentsBackend
    from pyagent_swarm.backends.native import NativeBackend
    from pyagent_swarm.contracts import TaskSpec

    class BindableFakeChatModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):  # type: ignore[no-untyped-def]
            return self

    model = BindableFakeChatModel(
        responses=[
            AIMessage(content="Deep research note https://example.org/deep")
        ]
    )
    native = NativeBackend()
    backend = DeepAgentsBackend(model, native_backend=native)
    runtime = SwarmRuntime(
        store=InMemoryRunStore(),
        backend=backend,
        limits=RunLimits(total_tokens=100_000, deadline_seconds=120),
    )
    coordinator = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Coordinate research.",
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )
    researcher = AgentDefinition.create(
        namespace="swarm",
        name="researcher",
        version="1.0.0",
        backend="deepagents",
        instructions="Research the question and cite sources.",
        tools=[],
        protocols=("research-report/v1",),
    )

    def coordinator_handler(context: ChildContext, task: Task) -> dict:
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": "What is recursion?"},
                protocol="research-report/v1",
            ),
        )
        results = session.wait([handle], mode="all", timeout=60)
        child = results[0].summary if results else "no result"
        return {
            "summary": f"Coordinated: {child}",
            "sources": ["https://example.org/recursive-delegation"],
        }

    runtime.register_definition(coordinator, handler=coordinator_handler)
    runtime.register_definition(researcher)
    result = runtime.run(
        workflow="mixed-dispatch",
        input={"question": "What is recursion?"},
        idempotency_key="compat-mixed-001",
    )
    assert result.status == TaskState.SUCCEEDED
    assert "Deep research note" in result.summary
    root = runtime.get_task(result.task_id)
    assert root is not None
    tasks = runtime.store.list_tasks(root.run_id)
    assert len(tasks) == 2
    child = next(t for t in tasks if t.parent_id == root.id)
    assert child.definition == "swarm/researcher@1.0.0"
    assert child.state == TaskState.SUCCEEDED


# ---------------------------------------------------------------------------
# A2A version mismatch
# ---------------------------------------------------------------------------


def test_compat_a2a_card_with_old_version_refused():
    """A remote card advertising A2A 0.2.0 is refused; only 0.3.0 is pinned."""

    def handler(task_input, cancel_event):
        return {"summary": "ok", "sources": []}

    card = AgentCard(
        name="remote-researcher",
        url="",
        version="1.0.0",
        protocol_version="0.2.0",
    )
    server = A2AServer("127.0.0.1", 0, SECRET, card, handler)
    with server:
        card.url = server.url
        client = RemoteAgentClient(card, tenant="tenant-1", secret=SECRET)
        with pytest.raises(A2AVersionMismatchError) as excinfo:
            client.fetch_agent_card()
        assert "0.2.0" in str(excinfo.value)


def test_compat_a2a_server_rejects_wrong_version_header():
    """The server answers 400 to a request carrying an unsupported A2A version."""

    def handler(task_input, cancel_event):
        return {"summary": "ok", "sources": []}

    card = AgentCard(name="remote-researcher", url="", version="1.0.0")
    server = A2AServer("127.0.0.1", 0, SECRET, card, handler)
    with server:
        body = json.dumps({"principal": "host", "tenant": "tenant-1"}).encode()
        request = urllib.request.Request(
            server.url + "/register",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-A2A-Version": "0.2.0",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request, timeout=5)
        assert excinfo.value.code == 400
        payload = json.loads(excinfo.value.read().decode())
        assert "0.2.0" in str(payload)


def test_compat_a2a_pinned_version_accepted():
    """The pinned 0.3.0 card and registration succeed end to end."""

    def handler(task_input, cancel_event):
        return {"summary": "ok", "sources": ["https://example.org/x"]}

    card = AgentCard(name="remote-researcher", url="", version="1.0.0")
    server = A2AServer("127.0.0.1", 0, SECRET, card, handler)
    with server:
        card.url = server.url
        client = RemoteAgentClient(card, tenant="tenant-1", secret=SECRET)
        fetched = client.fetch_agent_card()
        assert fetched.protocol_version == "0.3.0"
        assert client.pinned_version == "0.3.0"
        client.register(principal="host")
        assert client.registration_id is not None


# ---------------------------------------------------------------------------
# MCP version mismatch
# ---------------------------------------------------------------------------

_FAKE_MCP_SERVER = '''\
"""Minimal MCP server advertising an unsupported protocol version."""

import json
import sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    request = json.loads(line)
    if request.get("method") == "initialize":
        response = {
            "jsonrpc": "2.0",
            "id": request.get("id"),
            "result": {
                "protocolVersion": "1999-01-01",
                "capabilities": {},
                "serverInfo": {"name": "fake-old-server", "version": "0.0.1"},
            },
        }
        sys.stdout.write(json.dumps(response) + "\\n")
        sys.stdout.flush()
'''


def test_compat_mcp_old_server_version_refused(tmp_path: Path):
    """A server negotiating an unsupported MCP version is refused at start."""
    script = tmp_path / "old_mcp_server.py"
    script.write_text(_FAKE_MCP_SERVER, encoding="utf-8")
    gateway = MCPGateway(
        tenant="tenant-1",
        command=[sys.executable, str(script)],
        allowed_tools={"echo"},
    )
    with pytest.raises(MCPVersionMismatchError) as excinfo:
        gateway.start()
    assert "1999-01-01" in str(excinfo.value)


def test_compat_mcp_supported_versions_negotiate(tmp_path: Path):
    """The fixture server negotiates 2025-06-18 (2024-11-05 also supported)."""
    from pyagent_swarm.integrations.mcp import SUPPORTED_MCP_VERSIONS

    assert SUPPORTED_MCP_VERSIONS == ("2025-06-18", "2024-11-05")
    server_path = (
        Path(__file__).resolve().parent.parent
        / "examples"
        / "remote_delegation"
        / "mcp_server.py"
    )
    gateway = MCPGateway(
        tenant="tenant-1",
        command=[sys.executable, str(server_path)],
        allowed_tools={"task-1": {"echo"}},
    )
    with gateway:
        assert gateway.negotiated_version == "2025-06-18"
        assert "echo" in gateway.list_tools()
