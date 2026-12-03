"""Tests for pyagent_swarm.registry — Phase 2 acceptance gate (plan §17).

Each test is named for what it proves. Time is injected (``now``)
wherever expiry matters, so no test depends on the wall clock.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    Capability,
)
from pyagent_swarm.registry import (
    BootstrapToken,
    DiscoveryQuery,
    EndpointPolicy,
    RegisteredAgent,
    RegistrationRequest,
    Registry,
    load_registry_snapshot,
)


def _definition(digest: str = "digest-researcher") -> AgentDefinition:
    return AgentDefinition.create(
        namespace="pyagent",
        name="researcher",
        version="1.0.0",
        backend="native",
        instructions="research",
        tools=("search", "fetch"),
        protocols=("research-report/v1",),
    )


def _request(
    definition: AgentDefinition | None = None,
    tenant: str = "tenant_1",
    principal: str = "host-1",
    locator: str = "local://researcher-1",
    protocols: frozenset[str] = frozenset({"research-report/v1"}),
    advertised: frozenset[Capability] = frozenset({Capability.SPAWN_ADMISSION}),
    verified: frozenset[Capability] = frozenset({Capability.SPAWN_ADMISSION}),
    readiness: str = "ready",
) -> RegistrationRequest:
    definition = definition or _definition()
    return RegistrationRequest(
        tenant=tenant,
        principal=principal,
        namespace=definition.namespace,
        name=definition.name,
        version=definition.version,
        definition_digest=definition.digest,
        locator=locator,
        protocols=protocols,
        advertised_capabilities=advertised,
        verified_capabilities=verified,
        readiness=readiness,
    )


def _registry(
    definition: AgentDefinition | None = None, **kwargs
) -> Registry:
    definition = definition or _definition()
    kwargs.setdefault("approved_definitions", frozenset({definition.digest}))
    kwargs.setdefault("allowed_namespaces", frozenset({"pyagent"}))
    kwargs.setdefault("lease_seconds", 300)
    return Registry(**kwargs)


def _registered(
    registry: Registry,
    request: RegistrationRequest | None = None,
    tenant: str = "tenant_1",
    now: datetime | None = None,
) -> RegisteredAgent:
    token = registry.issue_bootstrap(tenant)
    return registry.register(token, request or _request(), now=now)


# ---------------------------------------------------------------------------
# Bootstrap admission
# ---------------------------------------------------------------------------


def test_spoofed_bootstrap_identity_rejected() -> None:
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    # Forged: same fields, signature computed with the wrong secret.
    forged = BootstrapToken(
        token_id=token.token_id,
        tenant=token.tenant,
        issued_at=token.issued_at,
        expires_at=token.expires_at,
        signature=token.sign(b"attacker-secret"),
    )
    with pytest.raises(AdmissionError, match="signature"):
        registry.register(forged, _request())
    # Tampered: a valid signature over a different tenant.
    tampered = BootstrapToken(
        token_id=token.token_id,
        tenant="tenant_2",
        issued_at=token.issued_at,
        expires_at=token.expires_at,
        signature=token.signature,
    )
    with pytest.raises(AdmissionError, match="signature"):
        registry.register(tampered, _request(tenant="tenant_2"))


def test_expired_bootstrap_token_rejected() -> None:
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1", ttl_seconds=60)
    expired_now = token.expires_at + timedelta(seconds=1)
    with pytest.raises(AdmissionError, match="expired"):
        registry.register(token, _request(), now=expired_now)


def test_replayed_bootstrap_token_rejected() -> None:
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    registry.register(token, _request())
    with pytest.raises(AdmissionError, match="already used"):
        registry.register(token, _request())


def test_bootstrap_token_for_wrong_tenant_rejected() -> None:
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    with pytest.raises(AdmissionError, match="tenant"):
        registry.register(token, _request(tenant="tenant_2"))


def test_valid_bootstrap_registers_with_lease_and_incarnation_1() -> None:
    registry = _registry()
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    agent = _registered(registry, now=now)
    assert agent.registration.incarnation == 1
    assert agent.registration.lease_expiry == now + timedelta(seconds=300)
    assert agent.registration.readiness == "ready"
    assert not agent.is_expired(now)
    assert registry.get(agent.id) is agent


# ---------------------------------------------------------------------------
# Leases, renewal, heartbeat, incarnation
# ---------------------------------------------------------------------------


def test_lease_renewal_extends_expiry() -> None:
    registry = _registry(lease_seconds=60)
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    agent = _registered(registry, now=start)
    renewed = registry.renew(agent.id, now=start + timedelta(seconds=30))
    assert renewed.registration.lease_expiry == start + timedelta(seconds=90)


def test_expired_registration_excluded_from_discovery_and_its_commits_fenced() -> None:
    registry = _registry(lease_seconds=60)
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    agent = _registered(registry, now=start)
    later = start + timedelta(seconds=61)
    # Excluded from discovery once the lease has passed.
    found = registry.discover(
        DiscoveryQuery(tenant="tenant_1", requester="host-1"), now=later
    )
    assert found == []
    assert registry.list_registrations(now=later) == []
    # And its commits are fenced: discovery exclusion alone is not
    # the revocation mechanism.
    with pytest.raises(AdmissionError, match="fenced"):
        registry.check_commit_allowed(agent.id, now=later)
    # Renewal of an expired lease is refused: re-register instead.
    with pytest.raises(AdmissionError, match="re-register"):
        registry.renew(agent.id, now=later)


def test_re_registration_after_expiry_bumps_incarnation() -> None:
    registry = _registry(lease_seconds=60)
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    first = _registered(registry, now=start)
    assert first.registration.incarnation == 1
    later = start + timedelta(seconds=61)
    second = _registered(registry, now=later)
    assert second.registration.incarnation == 2
    assert second.id != first.id
    assert not second.is_expired(later)


def test_heartbeat_renews_lease_and_publishes_readiness_and_load() -> None:
    registry = _registry(lease_seconds=60)
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    agent = _registered(registry, now=start)
    registry.heartbeat(
        agent.id, "draining", load=0.5, now=start + timedelta(seconds=30)
    )
    assert agent.registration.readiness == "draining"
    assert agent.load == 0.5
    assert agent.registration.lease_expiry == start + timedelta(seconds=90)
    # A draining agent is not discoverable and may not commit.
    assert registry.discover(
        DiscoveryQuery(tenant="tenant_1", requester="host-1"),
        now=start + timedelta(seconds=31),
    ) == []
    with pytest.raises(AdmissionError, match="not ready"):
        registry.check_commit_allowed(agent.id, now=start + timedelta(seconds=31))


def test_heartbeat_on_expired_registration_rejected() -> None:
    registry = _registry(lease_seconds=60)
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    agent = _registered(registry, now=start)
    with pytest.raises(AdmissionError, match="re-register"):
        registry.heartbeat(
            agent.id, "ready", now=start + timedelta(seconds=61)
        )


def test_prune_expired_drops_expired_but_keeps_incarnation_count() -> None:
    registry = _registry(lease_seconds=60)
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    _registered(registry, now=start)
    later = start + timedelta(seconds=61)
    assert registry.prune_expired(now=later) == 1
    assert registry.prune_expired(now=later) == 0
    # Incarnation history survives pruning: the next registration is 2.
    second = _registered(registry, now=later)
    assert second.registration.incarnation == 2


# ---------------------------------------------------------------------------
# Admission checks
# ---------------------------------------------------------------------------


def test_incompatible_protocol_profile_rejected_at_admission() -> None:
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    with pytest.raises(AdmissionError, match="incompatible protocol"):
        registry.register(
            token, _request(protocols=frozenset({"unknown-protocol/v9"}))
        )


def test_unapproved_definition_rejected_at_admission() -> None:
    registry = _registry()
    other = AgentDefinition.create(
        namespace="pyagent",
        name="rogue",
        version="1.0.0",
        backend="native",
        instructions="rogue",
    )
    token = registry.issue_bootstrap("tenant_1")
    with pytest.raises(AdmissionError, match="not an approved definition"):
        registry.register(token, _request(definition=other))


def test_unowned_namespace_rejected_at_admission() -> None:
    other = AgentDefinition.create(
        namespace="someone-else",
        name="researcher",
        version="1.0.0",
        backend="native",
        instructions="research",
    )
    registry = Registry(
        approved_definitions=frozenset({_definition().digest, other.digest}),
        allowed_namespaces=frozenset({"pyagent"}),
    )
    token = registry.issue_bootstrap("tenant_1")
    with pytest.raises(AdmissionError, match="not owned"):
        registry.register(token, _request(definition=other))


def test_endpoint_policy_rejects_plain_http_locator() -> None:
    registry = _registry()
    token = registry.issue_bootstrap("tenant_1")
    with pytest.raises(AdmissionError, match="scheme"):
        registry.register(token, _request(locator="http://example.org/agent"))


def test_endpoint_policy_rejects_blocked_host() -> None:
    registry = Registry(
        approved_definitions=frozenset({_definition().digest}),
        allowed_namespaces=frozenset({"pyagent"}),
        endpoint_policy=EndpointPolicy(blocked_hosts=frozenset({"evil.example.org"})),
    )
    token = registry.issue_bootstrap("tenant_1")
    with pytest.raises(AdmissionError, match="blocked"):
        registry.register(
            token, _request(locator="https://evil.example.org/agent")
        )


def test_advertised_capability_never_grants_authority() -> None:
    # An agent advertising a capability it has not verified must not
    # satisfy a discovery query for it — and must not count as live
    # for policy admission either (liveness is lease + readiness).
    registry = _registry()
    _registered(
        registry,
        _request(
            advertised=frozenset(
                {Capability.SPAWN_ADMISSION, Capability.TOOL_ADMISSION}
            ),
            verified=frozenset({Capability.SPAWN_ADMISSION}),
        ),
    )
    found = registry.discover(
        DiscoveryQuery(
            tenant="tenant_1",
            requester="host-1",
            required_capabilities=frozenset({Capability.TOOL_ADMISSION}),
        )
    )
    assert found == []


# ---------------------------------------------------------------------------
# Discovery: hard filters before ranking
# ---------------------------------------------------------------------------


def _discovery_registry() -> tuple[Registry, AgentDefinition]:
    definition = _definition()
    registry = Registry(
        approved_definitions=frozenset({definition.digest}),
        allowed_namespaces=frozenset({"pyagent"}),
        tenant_principals={"tenant_1": frozenset({"host-1", "host-2"})},
        lease_seconds=300,
    )
    return registry, definition


def _register_ranked(
    registry: Registry,
    definition: AgentDefinition,
    principal: str,
    locator: str,
    load: float,
    verified: frozenset[Capability],
    tenant: str = "tenant_1",
) -> RegisteredAgent:
    token = registry.issue_bootstrap(tenant)
    agent = registry.register(
        token,
        _request(
            definition=definition,
            tenant=tenant,
            principal=principal,
            locator=locator,
            verified=verified,
        ),
    )
    registry.heartbeat(agent.id, "ready", load=load)
    return agent


def test_discovery_returns_only_eligible_candidates() -> None:
    registry, definition = _discovery_registry()
    eligible = _register_ranked(
        registry,
        definition,
        "host-1",
        "local://eligible",
        load=0.9,
        verified=frozenset({Capability.SPAWN_ADMISSION}),
    )
    # Ineligible on every hard filter, each in its own way.
    _register_ranked(  # Wrong tenant.
        registry,
        definition,
        "host-1",
        "local://wrong-tenant",
        load=0.0,
        verified=frozenset({Capability.SPAWN_ADMISSION}),
        tenant="tenant_2",
    )
    _register_ranked(  # Not ready.
        registry,
        definition,
        "host-1",
        "local://not-ready",
        load=0.0,
        verified=frozenset({Capability.SPAWN_ADMISSION}),
    )
    not_ready = registry.list_registrations()[2]
    registry.heartbeat(not_ready.id, "not_ready")
    _register_ranked(  # Advertised but not verified.
        registry,
        definition,
        "host-1",
        "local://unverified",
        load=0.0,
        verified=frozenset(),
    )
    found = registry.discover(
        DiscoveryQuery(
            tenant="tenant_1",
            requester="host-1",
            required_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
        )
    )
    assert [candidate.agent.id for candidate in found] == [eligible.id]


def test_discovery_filters_ineligible_even_when_they_rank_higher_on_relevance() -> None:
    registry, definition = _discovery_registry()
    # The ineligible agent matches MORE desired capabilities and has
    # lower load — it would win any ranking — but it only advertises
    # the required capability and never verified it.
    _register_ranked(
        registry,
        definition,
        "host-1",
        "local://flashy",
        load=0.0,
        verified=frozenset(),
    )
    flashy = registry.list_registrations()[0]
    assert flashy.registration.advertised_capabilities == frozenset(
        {Capability.SPAWN_ADMISSION}
    )
    modest = _register_ranked(
        registry,
        definition,
        "host-1",
        "local://modest",
        load=0.9,
        verified=frozenset({Capability.SPAWN_ADMISSION}),
    )
    found = registry.discover(
        DiscoveryQuery(
            tenant="tenant_1",
            requester="host-1",
            required_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
            desired_capabilities=frozenset(
                {Capability.SPAWN_ADMISSION, Capability.TOOL_ADMISSION}
            ),
        )
    )
    assert [candidate.agent.id for candidate in found] == [modest.id]


def test_discovery_ranks_by_relevance_then_load() -> None:
    registry, definition = _discovery_registry()
    low_relevance = _register_ranked(
        registry,
        definition,
        "host-1",
        "local://low-relevance",
        load=0.0,
        verified=frozenset({Capability.SPAWN_ADMISSION}),
    )
    high_relevance_busy = _register_ranked(
        registry,
        definition,
        "host-1",
        "local://high-relevance-busy",
        load=0.9,
        verified=frozenset(
            {Capability.SPAWN_ADMISSION, Capability.TOOL_ADMISSION}
        ),
    )
    high_relevance_idle = _register_ranked(
        registry,
        definition,
        "host-1",
        "local://high-relevance-idle",
        load=0.1,
        verified=frozenset(
            {Capability.SPAWN_ADMISSION, Capability.TOOL_ADMISSION}
        ),
    )
    found = registry.discover(
        DiscoveryQuery(
            tenant="tenant_1",
            requester="host-1",
            required_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
            desired_capabilities=frozenset({Capability.TOOL_ADMISSION}),
        )
    )
    assert [candidate.agent.id for candidate in found] == [
        high_relevance_idle.id,
        high_relevance_busy.id,
        low_relevance.id,
    ]
    assert [candidate.relevance for candidate in found] == [2, 2, 1]


def test_discovery_rejects_unauthorized_requester() -> None:
    registry, definition = _discovery_registry()
    _register_ranked(
        registry,
        definition,
        "host-1",
        "local://eligible",
        load=0.0,
        verified=frozenset({Capability.SPAWN_ADMISSION}),
    )
    assert (
        registry.discover(
            DiscoveryQuery(tenant="tenant_1", requester="mallory")
        )
        == []
    )


def test_discovery_requires_requested_protocols() -> None:
    registry, definition = _discovery_registry()
    _register_ranked(
        registry,
        definition,
        "host-1",
        "local://eligible",
        load=0.0,
        verified=frozenset({Capability.SPAWN_ADMISSION}),
    )
    assert (
        registry.discover(
            DiscoveryQuery(
                tenant="tenant_1",
                requester="host-1",
                protocols=frozenset({"other-protocol/v1"}),
            )
        )
        == []
    )
    assert (
        len(
            registry.discover(
                DiscoveryQuery(
                    tenant="tenant_1",
                    requester="host-1",
                    protocols=frozenset({"research-report/v1"}),
                )
            )
        )
        == 1
    )


def test_discovery_cache_never_outlives_registration_leases() -> None:
    registry = _registry(lease_seconds=60)
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    agent = _registered(registry, now=start)
    query = DiscoveryQuery(tenant="tenant_1", requester="host-1")
    first = registry.discover(query, now=start)
    assert [candidate.agent.id for candidate in first] == [agent.id]
    # The cache entry was built from a lease expiring at start+60s:
    # after expiry the cached result must not be served.
    assert registry.discover(query, now=start + timedelta(seconds=61)) == []
    # And a lease renewed before expiry keeps the agent discoverable
    # past the original expiry (fresh cache entry, fresh lease).
    registry.renew(agent.id, now=start + timedelta(seconds=30))
    assert [
        candidate.agent.id
        for candidate in registry.discover(
            query, now=start + timedelta(seconds=62)
        )
    ] == [agent.id]


def test_has_live_registration_for_policy_admission() -> None:
    registry = _registry(lease_seconds=60)
    definition = _definition()
    start = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    assert not registry.has_live_registration(
        definition.digest, "tenant_1", now=start
    )
    _registered(registry, now=start)
    assert registry.has_live_registration(
        definition.digest, "tenant_1", now=start
    )
    assert not registry.has_live_registration(
        definition.digest, "tenant_1", now=start + timedelta(seconds=61)
    )


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------


def test_snapshot_round_trip(tmp_path) -> None:
    registry = _registry()
    agent = _registered(registry)
    path = tmp_path / "registry.json"
    registry.dump_snapshot(path)
    entries = load_registry_snapshot(path)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["id"] == agent.id
    assert entry["tenant"] == "tenant_1"
    assert entry["incarnation"] == 1
    assert entry["verified_capabilities"] == ["spawn_admission"]
    assert entry["lease_expiry"] is not None
    assert "signature" not in entry
    assert "secret" not in str(entry)


def test_load_registry_snapshot_rejects_non_snapshot(tmp_path) -> None:
    path = tmp_path / "not-a-snapshot.json"
    path.write_text('{"hello": "world"}', encoding="utf-8")
    with pytest.raises(AdmissionError, match="not a registry snapshot"):
        load_registry_snapshot(path)
