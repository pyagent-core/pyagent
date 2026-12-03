"""Runnable remote-delegation example (plan §15, §17 Phase 5).

Runs end to end over the real transports, with nothing mocked:

- A2A: a real :class:`~pyagent_swarm.integrations.a2a.A2AServer`
  (stdlib ``http.server`` in a thread) serves an Agent Card, accepts an
  HMAC-signed registration, and executes a research task in a worker
  thread. A real :class:`~pyagent_swarm.integrations.a2a.RemoteAgentClient`
  fetches the card, pins the A2A version, registers, delegates the
  task, subscribes to its state updates, waits for completion, and
  receives an artifact back. A second, slow delegation is cancelled
  mid-flight to show cancellation reconciliation.
- MCP: a real :class:`~pyagent_swarm.integrations.mcp.MCPGateway`
  spawns ``mcp_server.py`` over stdio, negotiates the MCP protocol
  version, lists its tools, and calls ``echo`` and ``read_note`` —
  the latter with a credential the gateway injects per call.

Usage (from the package root, ``packages/pyagent-swarm``)::

    PYTHONPATH=src python3 examples/remote_delegation/run_example.py

Both deployments are local (``127.0.0.1`` + a subprocess); no network
beyond loopback and no provider are involved.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import threading

HERE = Path(__file__).resolve().parent
PACKAGE_SRC = HERE.parent.parent / "src"
if str(PACKAGE_SRC) not in sys.path:
    sys.path.insert(0, str(PACKAGE_SRC))

from pyagent_swarm.contracts import TaskState  # noqa: E402
from pyagent_swarm.integrations.a2a import (  # noqa: E402
    A2AServer,
    AgentCard,
    RemoteAgentClient,
)
from pyagent_swarm.integrations.mcp import MCPGateway  # noqa: E402

SHARED_SECRET = "example-shared-secret"
QUESTION = "Compare approaches to recursive delegation."


def research_handler(task_input: dict, cancel_event: threading.Event) -> dict:
    """Remote research work: slow tasks cooperate with cancellation."""
    text = str(task_input.get("text", ""))
    if "slow" in text:
        for _ in range(30):
            if cancel_event.is_set():
                return {"summary": "cancelled by request", "sources": []}
            time.sleep(0.1)
    return {
        "summary": f"Remote research note on: {text}",
        "sources": ["https://example.org/remote-source-1"],
        "artifacts": [
            {
                "name": "research-note.md",
                "content": f"# Remote research\n\n{text}\n",
                "mediaType": "text/markdown",
            }
        ],
    }


def run_a2a() -> None:
    card = AgentCard(
        name="remote-researcher",
        url="",  # filled in once the server has bound a port
        version="1.0.0",
        capabilities=["research"],
        skills=["search"],
        description="Remote researcher for the Phase 5 example.",
    )
    server = A2AServer("127.0.0.1", 0, SHARED_SECRET, card, research_handler)
    with server:
        card.url = server.url
        client = RemoteAgentClient(
            card, tenant="example", secret=SHARED_SECRET, base_url=server.url
        )
        fetched = client.fetch_agent_card()
        print(f"agent card: {fetched.name} (A2A {fetched.protocol_version})")
        registration = client.register(principal="example-host")
        print(f"registered: {registration['registrationId']}")
        delegation = client.delegate({"question": QUESTION}, idempotency_key="example-research-001")
        print(
            f"delegated: local {delegation.local_task_id} -> remote "
            f"{delegation.remote_task_id} "
            f"(boundary: {delegation.enforcement_boundary})"
        )
        events = client.subscribe(delegation.remote_task_id, timeout=10)
        print(f"subscription events: {[e['state'] for e in events]}")
        done = client.wait_for(delegation.remote_task_id, timeout=10)
        assert done.state == TaskState.SUCCEEDED, done
        print(f"remote result: {done.result.get('summary')}")
        print(f"artifacts: {[a['name'] for a in done.artifacts]}")
        assert done.artifacts, "remote task must return an artifact"

        # Cancellation reconciliation: a slow task is cancelled while
        # it is still working, so the first report is "pending".
        slow = client.delegate(
            {"question": "slow research task"}, idempotency_key="example-slow-001"
        )
        time.sleep(0.2)
        cancellation = client.cancel(slow.remote_task_id)
        print(f"cancellation: {cancellation.status} ({cancellation.detail})")
        settled = client.wait_for(slow.remote_task_id, timeout=10)
        print(f"slow task settled as: {settled.state.value}")
        assert settled.state in (TaskState.CANCELLED, TaskState.SUCCEEDED), settled


def run_mcp() -> None:
    gateway = MCPGateway(
        tenant="example",
        command=[sys.executable, str(HERE / "mcp_server.py")],
        allowed_tools={"example-task": {"echo", "add", "read_note"}},
        credentials={"read_note": {"api_key": "fixture-secret-key"}},
    )
    try:
        print(f"MCP tools discovered: {gateway.list_tools()}")
        print(f"MCP protocol negotiated: {gateway.negotiated_version}")
        echo = gateway.call_tool("example-task", "echo", {"text": "hello remote"})
        print(f"echo: {echo['content'][0]['text']}")
        total = gateway.call_tool("example-task", "add", {"a": 2, "b": 3})
        print(f"add: {total['content'][0]['text']}")
        note = gateway.call_tool("example-task", "read_note", {})
        print(f"read_note: {note['content'][0]['text']}")
        assert "fixture-secret-key" not in str(note), "credential leaked to caller"
        report = gateway.authorize_tool_call("example-task", "read_note", {})
        print(
            f"authorization report: authorized={report['authorized']} "
            f"boundary={report['enforcement_boundary']}"
        )
    finally:
        gateway.close()


def main() -> int:
    print("== A2A remote delegation ==")
    run_a2a()
    print("== MCP tool gateway ==")
    run_mcp()
    print("remote delegation example: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
