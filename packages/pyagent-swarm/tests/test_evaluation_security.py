"""Phase 6 evaluation — security-boundary suite (plan §17).

Each test proves a refusal: a spoofed identity, a cross-tenant access,
a credential that must never leak, an egress attempt outside the
allowlist. Nothing here asserts that an attack "probably" fails — the
refusal is the asserted outcome, with the diagnostic named.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from pyagent_swarm.contracts import (
    AdmissionError,
    Capability,
    UnsupportedCapabilityError,
)
from pyagent_swarm.integrations.a2a import (
    A2AError,
    A2AServer,
    AgentCard,
    RemoteAgentClient,
)
from pyagent_swarm.integrations.mcp import MCPGateway
from pyagent_swarm.messaging import MailboxRouter, MessageEnvelope
from pyagent_swarm.registry import (
    DiscoveryQuery,
    RegistrationRequest,
    Registry,
)
from pyagent_swarm.runtime import utcnow
from pyagent_swarm.supervised import (
    EgressDenied,
    EgressPolicy,
    SupervisedWorkerProfile,
)

SECRET = "fixture-shared-secret"


def _registration_request(**overrides) -> RegistrationRequest:
    values = {
        "tenant": "tenant_1",
        "principal": "host-1",
        "namespace": "pyagent",
        "name": "researcher",
        "version": "1.0.0",
        "definition_digest": "digest-researcher",
        "locator": "local://researcher-1",
        "protocols": frozenset({"research-report/v1"}),
        "verified_capabilities": frozenset({Capability.SPAWN_ADMISSION}),
    }
    values.update(overrides)
    return RegistrationRequest(**values)


def _registry() -> Registry:
    return Registry(
        approved_definitions=frozenset({"digest-researcher"}),
        allowed_namespaces=frozenset({"pyagent"}),
    )


# ---------------------------------------------------------------------------
# Spoofed identity
# ---------------------------------------------------------------------------


def test_security_forged_bootstrap_token_rejected():
    """A token signed under a different secret fails verification."""
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    forged = replace(token, signature="0" * 64)
    with pytest.raises(AdmissionError, match="failed signature verification"):
        registry.register(forged, _registration_request())


def test_security_bootstrap_token_from_another_tenant_rejected():
    """A genuine token for tenant_2 cannot register a tenant_1 agent."""
    registry = _registry()
    token = registry.issue_bootstrap("tenant_2")
    with pytest.raises(AdmissionError):
        registry.register(token, _registration_request(tenant="tenant_1"))


def test_security_expired_bootstrap_token_rejected():
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1", ttl_seconds=1)
    with pytest.raises(AdmissionError, match="expired"):
        registry.register(
            token,
            _registration_request(),
            now=utcnow() + timedelta(seconds=60),
        )


def test_security_replayed_bootstrap_token_rejected():
    """A single-use token cannot register a second agent."""
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    registry.register(token, _registration_request())
    with pytest.raises(AdmissionError, match="already used"):
        registry.register(token, _registration_request(name="researcher-2"))


def test_security_wrong_secret_a2a_registration_refused():
    """A2A registration with the wrong shared secret is a 401, not a registration."""

    def handler(task_input, cancel_event):
        return {"summary": "ok", "sources": []}

    card = AgentCard(name="remote-researcher", url="", version="1.0.0")
    server = A2AServer("127.0.0.1", 0, SECRET, card, handler)
    with server:
        card.url = server.url
        impostor = RemoteAgentClient(card, tenant="tenant-1", secret="wrong-secret")
        with pytest.raises(A2AError):
            impostor.register(principal="host")
        assert impostor.registration_id is None


def test_security_unconfigured_a2a_delegate_refused():
    """Without a secret and a URL, remote delegation refuses outright."""
    card = AgentCard(
        name="remote-researcher", url="http://127.0.0.1:9", version="1.0.0"
    )
    client = RemoteAgentClient(card, tenant="tenant-1")
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        client.delegate({"question": "hi"})
    assert excinfo.value.diagnostic_code == "a2a_unsupported"


# ---------------------------------------------------------------------------
# Cross-tenant access
# ---------------------------------------------------------------------------


def test_security_cross_tenant_discovery_returns_nothing():
    """Discovery is tenant-scoped: tenant_2 sees none of tenant_1's agents."""
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    registry.register(token, _registration_request())
    found = registry.discover(
        DiscoveryQuery(
            tenant="tenant_2",
            requester="host-2",
            required_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
        )
    )
    assert found == []
    own = registry.discover(
        DiscoveryQuery(
            tenant="tenant_1",
            requester="host-1",
            required_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
        )
    )
    assert len(own) == 1


def test_security_unregistered_peer_message_refused():
    """Two registered sibling tasks cannot message without a peer grant."""
    router = MailboxRouter()
    router.register_task("root")
    router.register_task("child_a", parent_id="root")
    router.register_task("child_b", parent_id="root")
    envelope = MessageEnvelope(
        message_id="msg_peer_1",
        run_id="run_1",
        task_id="child_b",
        sender="child_a",
        recipient="child_b",
        kind="request",
        payload={"text": "hi"},
    )
    with pytest.raises(AdmissionError):
        router.send(envelope)
    router.grant_peer("child_a", "child_b")
    router.send(envelope)  # granted: delivered
    assert router.mailbox_for("child_b").count() == 1


def test_security_revoked_peer_grant_refused():
    router = MailboxRouter()
    router.register_task("root")
    router.register_task("child_a", parent_id="root")
    router.register_task("child_b", parent_id="root")
    grant = router.grant_peer("child_a", "child_b")
    router.revoke_grant(grant.grant_id)
    envelope = MessageEnvelope(
        message_id="msg_peer_2",
        run_id="run_1",
        task_id="child_b",
        sender="child_a",
        recipient="child_b",
        kind="request",
        payload={"text": "hi"},
    )
    with pytest.raises(AdmissionError):
        router.send(envelope)


# ---------------------------------------------------------------------------
# Credential leakage
# ---------------------------------------------------------------------------


def test_security_brokered_credential_never_leaks_to_results():
    """A brokered secret is scrubbed from results and absent from the audit log."""
    profile = SupervisedWorkerProfile(worker_id="worker_a")
    handle = profile.credential_handle("payment-api", "sk-live-SECRET-VALUE")
    result = profile.broker.invoke(
        handle, lambda secret, payload: f"called with {secret}"
    )
    assert result == "called with [REDACTED]"
    assert "sk-live-SECRET-VALUE" not in str(profile.broker.call_log())
    assert "sk-live-SECRET-VALUE" not in str(profile.audit())


def test_security_revoked_credential_cannot_be_used():
    profile = SupervisedWorkerProfile(worker_id="worker_a")
    handle = profile.credential_handle("payment-api", "sk-live-SECRET-VALUE")
    profile.broker.revoke(handle)
    with pytest.raises(Exception, match="revoked"):
        profile.broker.invoke(handle, lambda secret, payload: "x")


def test_security_mcp_credential_not_returned_to_caller(tmp_path: Path):
    """The MCP gateway injects credentials server-side; the caller never sees them."""
    server_path = (
        Path(__file__).resolve().parent.parent
        / "examples"
        / "remote_delegation"
        / "mcp_server.py"
    )
    gateway = MCPGateway(
        tenant="tenant-1",
        command=[sys.executable, str(server_path)],
        allowed_tools={"task-1": {"echo", "read_note"}},
        credentials={"read_note": {"api_key": "fixture-secret-key"}},
    )
    with gateway:
        assert gateway.negotiated_version == "2025-06-18"
        result = gateway.call_tool("task-1", "read_note", {"note_id": "n1"})
        assert "fixture-secret-key" not in str(result)


def test_security_mcp_unauthorized_tool_refused(tmp_path: Path):
    """A tool outside the task's allowlist is refused with the boundary named."""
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
        with pytest.raises(AdmissionError) as excinfo:
            gateway.call_tool("task-1", "read_note", {"note_id": "n1"})
        assert "tool_not_authorized_for_task" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Egress denial
# ---------------------------------------------------------------------------


def test_security_egress_outside_allowlist_denied_and_audited():
    profile = SupervisedWorkerProfile(
        worker_id="worker_a",
        egress_policy=EgressPolicy(allowed_hosts=frozenset({"api.example.org"})),
    )
    assert profile.egress("https://api.example.org/v1") == "https://api.example.org/v1"
    with pytest.raises(EgressDenied):
        profile.egress("https://evil.example.org/exfil")
    assert profile.gate.denied() == ["https://evil.example.org/exfil"]
    assert profile.gate.allowed() == ["https://api.example.org/v1"]


def test_security_egress_subdomain_not_implicitly_allowed():
    profile = SupervisedWorkerProfile(
        worker_id="worker_a",
        egress_policy=EgressPolicy(allowed_hosts=frozenset({"api.example.org"})),
    )
    with pytest.raises(EgressDenied):
        profile.egress("https://sub.api.example.org/v1")
