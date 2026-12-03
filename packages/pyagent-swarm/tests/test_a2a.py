"""Tests for the real A2A client/server (plan §15.1, §17 Phase 5).

Every test runs against a REAL in-process HTTP server (stdlib
``http.server`` in a thread) — no mocked transport, no fake client.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import threading

import pytest

from pyagent_swarm.contracts import TaskState
from pyagent_swarm.integrations.a2a import (
    A2AAuthenticationError,
    A2AError,
    A2AServer,
    A2AVersionMismatchError,
    AgentCard,
    CancellationStatus,
    RemoteAgentClient,
    _sign,
)

SECRET = "test-shared-secret"
WRONG_SECRET = "not-the-secret"


def _handler(calls: list, cancel_seen: list):
    def handle(task_input: dict, cancel_event: threading.Event) -> dict:
        calls.append(task_input.get("text", ""))
        text = str(task_input.get("text", ""))
        if "slow" in text:
            for _ in range(100):
                if cancel_event.is_set():
                    cancel_seen.append(True)
                    return {"summary": "cancelled by request", "sources": []}
                time.sleep(0.05)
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

    return handle


@pytest.fixture
def deployment():
    """One server + one configured client, both torn down after the test."""
    calls: list = []
    cancel_seen: list = []
    card = AgentCard(
        name="remote-researcher",
        url="",
        version="1.0.0",
        capabilities=["research"],
        skills=["search"],
    )
    server = A2AServer("127.0.0.1", 0, SECRET, card, _handler(calls, cancel_seen))
    server.start()
    card.url = server.url
    client = RemoteAgentClient(card, tenant="tenant-1", secret=SECRET, base_url=server.url)
    yield {
        "server": server,
        "client": client,
        "card": card,
        "calls": calls,
        "cancel_seen": cancel_seen,
    }
    server.stop()


def _raw_post(url: str, body: bytes, headers: dict) -> tuple[int, dict]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw.decode("utf-8")) if raw else {}


def test_agent_card_fetch_pins_version(deployment):
    client = deployment["client"]
    card = client.fetch_agent_card()
    assert card.name == "remote-researcher"
    assert card.protocol_version == "0.3.0"
    assert client.pinned_version == "0.3.0"
    assert card.capabilities == ["research"]


def test_authenticated_registration(deployment):
    client = deployment["client"]
    registration = client.register(principal="host-1")
    assert registration["registrationId"]
    assert registration["protocolVersion"] == "0.3.0"
    assert client.registration_id == registration["registrationId"]


def test_wrong_signature_registration_rejected(deployment):
    server = deployment["server"]
    card = deployment["card"]
    bad_client = RemoteAgentClient(
        card, tenant="tenant-1", secret=WRONG_SECRET, base_url=server.url
    )
    with pytest.raises(A2AAuthenticationError):
        bad_client.register(principal="host-1")


def test_unsigned_request_rejected(deployment):
    server = deployment["server"]
    body = json.dumps({"principal": "host-1", "tenant": "tenant-1"}).encode()
    status, _payload = _raw_post(
        server.url + "/register",
        body,
        {"Content-Type": "application/json", "X-A2A-Version": "0.3.0"},
    )
    assert status == 401


def test_version_mismatch_is_explicit_error():
    card = AgentCard(name="future-agent", url="", version="1.0.0", protocol_version="9.9.9")
    server = A2AServer("127.0.0.1", 0, SECRET, card, _handler([], []))
    server.start()
    try:
        card.url = server.url
        client = RemoteAgentClient(card, tenant="tenant-1", secret=SECRET, base_url=server.url)
        with pytest.raises(A2AVersionMismatchError) as excinfo:
            client.fetch_agent_card()
        assert "9.9.9" in str(excinfo.value)
        assert "0.3.0" in str(excinfo.value)
    finally:
        server.stop()


def test_rpc_version_mismatch_is_explicit_error(deployment):
    server = deployment["server"]
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "x"}}
    ).encode()
    signature = _sign(SECRET.encode(), "POST", "/", body)
    status, payload = _raw_post(
        server.url + "/",
        body,
        {
            "Content-Type": "application/json",
            "X-A2A-Version": "9.9.9",
            "X-A2A-Signature": signature,
        },
    )
    assert status == 200
    assert payload["error"]["code"] == -32002
    assert "version" in payload["error"]["message"].lower()


def test_task_send_and_subscribe(deployment):
    client = deployment["client"]
    delegation = client.delegate(
        {"question": "Compare approaches to recursive delegation."},
        idempotency_key="send-sub-001",
    )
    assert delegation.state in (
        TaskState.PENDING,
        TaskState.RUNNING,
        TaskState.SUCCEEDED,  # a fast handler may finish before send returns
    )
    assert delegation.remote_task_id
    assert delegation.remote_task_id != delegation.local_task_id
    assert delegation.enforcement_boundary == "external contract-only execution"
    mapping = client.mappings[delegation.local_task_id]
    assert mapping.remote_task_id == delegation.remote_task_id
    assert mapping.remote_context_id == delegation.remote_context_id

    events = client.subscribe(delegation.remote_task_id, timeout=10)
    states = [e["state"] for e in events]
    assert states[0] == "submitted"
    assert "working" in states
    assert states[-1] == "completed"

    done = client.wait_for(delegation.remote_task_id, timeout=10)
    assert done.state == TaskState.SUCCEEDED
    assert "Remote research note" in done.result["summary"]
    assert done.artifacts[0]["name"] == "research-note.md"


def test_duplicate_delivery_deduplicated(deployment):
    client = deployment["client"]
    calls = deployment["calls"]
    first = client.delegate({"question": "dedupe me"}, idempotency_key="dedupe-001")
    second = client.delegate({"question": "dedupe me"}, idempotency_key="dedupe-001")
    assert second.remote_task_id == first.remote_task_id
    assert second.local_task_id == first.local_task_id
    client.wait_for(first.remote_task_id, timeout=10)
    assert len(calls) == 1, "duplicate send must not re-execute the remote task"


def test_duplicate_message_id_deduplicated_at_server(deployment):
    client = deployment["client"]
    calls = deployment["calls"]
    result = client._rpc(  # test drives the raw RPC layer
        "message/send",
        {
            "message": {
                "messageId": "msg-dup-001",
                "role": "user",
                "parts": [{"kind": "text", "text": "server dedupe"}],
            }
        },
    )
    again = client._rpc(
        "message/send",
        {
            "message": {
                "messageId": "msg-dup-001",
                "role": "user",
                "parts": [{"kind": "text", "text": "server dedupe"}],
            }
        },
    )
    assert again["id"] == result["id"]
    client.wait_for(result["id"], timeout=10)
    assert calls.count("server dedupe") == 1


def test_reconnect_resumes_without_duplication(deployment):
    client = deployment["client"]
    delegation = client.delegate({"question": "reconnect me"}, idempotency_key="reconnect-001")
    first_events = client.subscribe(delegation.remote_task_id, timeout=10)
    assert first_events[-1]["state"] == "completed"
    assert client.reconnect() is True
    # Resuming from the stored cursor yields no replayed events.
    second_events = client.subscribe(delegation.remote_task_id, timeout=2)
    assert second_events == []
    done = client.wait_for(delegation.remote_task_id, timeout=5)
    assert done.state == TaskState.SUCCEEDED


def test_remote_cancellation_pending_then_confirmed(deployment):
    client = deployment["client"]
    delegation = client.delegate({"question": "slow research task"}, idempotency_key="cancel-001")
    time.sleep(0.3)  # let the remote task reach "working"
    result = client.cancel(delegation.remote_task_id)
    assert result.status == CancellationStatus.PENDING
    assert result.remote_task_id == delegation.remote_task_id
    done = client.wait_for(delegation.remote_task_id, timeout=10)
    assert done.state == TaskState.CANCELLED
    assert deployment["cancel_seen"], "handler must observe the cancel event"
    confirmed = client.cancel(delegation.remote_task_id)
    assert confirmed.status == CancellationStatus.CONFIRMED


def test_remote_cancellation_of_completed_task_is_uncertain(deployment):
    client = deployment["client"]
    delegation = client.delegate({"question": "quick task"}, idempotency_key="cancel-002")
    done = client.wait_for(delegation.remote_task_id, timeout=10)
    assert done.state == TaskState.SUCCEEDED
    result = client.cancel(delegation.remote_task_id)
    assert result.status == CancellationStatus.UNCERTAIN
    assert result.state == TaskState.SUCCEEDED
    assert "terminal" in result.detail


def test_remote_cancellation_of_unknown_task_is_uncertain(deployment):
    client = deployment["client"]
    result = client.cancel("rtask_does_not_exist")
    assert result.status == CancellationStatus.UNCERTAIN


def test_unknown_remote_task_is_an_error(deployment):
    client = deployment["client"]
    with pytest.raises(A2AError):
        client.get_remote_task("rtask_does_not_exist")


def test_two_deployments_exchange_tasks_and_artifacts():
    """End to end: two independent deployments exchange tasks/artifacts."""
    calls_a: list = []
    calls_b: list = []
    card_a = AgentCard(name="deployment-a", url="", version="1.0.0")
    card_b = AgentCard(name="deployment-b", url="", version="1.0.0")
    server_a = A2AServer("127.0.0.1", 0, "secret-a", card_a, _handler(calls_a, []))
    server_b = A2AServer("127.0.0.1", 0, "secret-b", card_b, _handler(calls_b, []))
    server_a.start()
    server_b.start()
    try:
        card_a.url = server_a.url
        card_b.url = server_b.url
        client_to_b = RemoteAgentClient(
            card_b, tenant="tenant-a", secret="secret-b", base_url=server_b.url
        )
        client_to_a = RemoteAgentClient(
            card_a, tenant="tenant-b", secret="secret-a", base_url=server_a.url
        )
        to_b = client_to_b.delegate({"question": "A asks B"}, idempotency_key="e2e-a-b")
        to_a = client_to_a.delegate({"question": "B asks A"}, idempotency_key="e2e-b-a")
        done_b = client_to_b.wait_for(to_b.remote_task_id, timeout=10)
        done_a = client_to_a.wait_for(to_a.remote_task_id, timeout=10)
        assert done_b.state == TaskState.SUCCEEDED
        assert done_a.state == TaskState.SUCCEEDED
        assert done_b.artifacts[0]["name"] == "research-note.md"
        assert done_a.artifacts[0]["name"] == "research-note.md"
        assert "A asks B" in done_b.result["summary"]
        assert "B asks A" in done_a.result["summary"]
        assert calls_a == ["B asks A"]
        assert calls_b == ["A asks B"]
    finally:
        server_a.stop()
        server_b.stop()


def test_server_restart_mid_task_preserves_tracking_and_reconciles():
    """Network interruption: server restarts mid-task; the client keeps
    its local tracking (mapping, idempotency key, local task id) and
    reconciles the outcome by re-issuing under the same stable message
    id. The restarted server has no memory of the lost in-flight task,
    so the remote work runs again on the new server — exactly-once
    remote execution across a restart would need durable server-side
    state (Phase 3 RunStore), which this in-memory server does not
    claim; what is preserved and reconciled is the client's tracking
    and the final outcome.
    """
    calls: list = []
    card = AgentCard(name="restartable", url="", version="1.0.0")
    server = A2AServer("127.0.0.1", 0, SECRET, card, _handler(calls, []))
    server.start()
    port = server.port
    try:
        card.url = server.url
        client = RemoteAgentClient(card, tenant="tenant-1", secret=SECRET, base_url=server.url)
        delegation = client.delegate(
            {"question": "slow restart task"}, idempotency_key="restart-001"
        )
        local_id = delegation.local_task_id
        time.sleep(0.3)  # task is working when the server goes away
        server.stop()
        with pytest.raises((A2AError, urllib.error.URLError)):
            client.get_remote_task(delegation.remote_task_id)
        # Restart on the same port with the same secret and handler.
        server2 = A2AServer("127.0.0.1", port, SECRET, card, _handler(calls, []))
        server2.start()
        try:
            assert client.reconnect() is True
            reconciled = client.delegate(
                {"question": "slow restart task"}, idempotency_key="restart-001"
            )
            assert reconciled.local_task_id == local_id
            assert reconciled.remote_task_id != delegation.remote_task_id
            done = client.wait_for(reconciled.remote_task_id, timeout=15)
            assert done.state == TaskState.SUCCEEDED
            assert done.artifacts[0]["name"] == "research-note.md"
            mapping = client.mappings[local_id]
            assert mapping.remote_task_id == reconciled.remote_task_id
        finally:
            server2.stop()
    finally:
        server.stop()
