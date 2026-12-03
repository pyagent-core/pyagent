"""Authenticated self-registration and capability discovery (Phase 2).

Implements plan section 9 (registration/discovery):

- Bootstrap admission: the host issues a short-lived bootstrap
  identity; an instance proves it holds one by presenting a token
  whose HMAC-SHA256 signature over the registry secret verifies with
  :func:`hmac.compare_digest`. A bootstrap token is single-use and
  expires; a forged, expired, replayed, or wrong-tenant token is
  rejected with :class:`AdmissionError`. There is no plain string
  comparison of secrets anywhere in this module.
- Registration leases: every registration carries a renewable lease
  with an expiry. Heartbeats renew the lease and publish readiness.
  Renewing or heartbeating an expired registration is refused — the
  instance must re-register, and re-registration after expiry bumps
  the incarnation id, so a new incarnation is never confused with the
  old one. Expired registrations are excluded from discovery, and
  :meth:`Registry.check_commit_allowed` fences their state commits:
  removing an agent from search alone does not revoke its access.
- Capability discovery: hard filters are applied before ranking —
  tenant visibility, authorization, protocol/schema compatibility,
  approved definitions, readiness, lease validity, and endpoint
  policy. Only then are eligible candidates ranked by capability
  relevance and load. Discovery cache entries never outlive the
  registration leases they were built from. Advertised capabilities
  are claims; only *verified* capabilities satisfy a query, so a
  capability claim never grants authority by itself.

Imports only :mod:`pyagent_swarm.contracts` and the standard library.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pyagent_swarm.contracts import (
    AdmissionError,
    AgentRegistration,
    Capability,
    canonical_digest,
    new_id,
    utcnow,
)

__all__ = [
    "BootstrapToken",
    "DiscoveryCandidate",
    "DiscoveryQuery",
    "EndpointPolicy",
    "RegisteredAgent",
    "RegistrationRequest",
    "Registry",
    "load_registry_snapshot",
]

_DEFAULT_LEASE_SECONDS = 300
_DEFAULT_BOOTSTRAP_TTL_SECONDS = 60
_DEFAULT_CACHE_TTL_SECONDS = 30
_READINESS_VALUES = frozenset({"ready", "not_ready", "draining"})


# ---------------------------------------------------------------------------
# Bootstrap identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BootstrapToken:
    """A short-lived bootstrap identity issued by the host.

    ``signature`` is HMAC-SHA256 (hex) over the canonical token
    payload, keyed by the registry secret. The token is single-use:
    once a registration consumes it, presenting it again is rejected.
    """

    token_id: str
    tenant: str
    issued_at: datetime
    expires_at: datetime
    signature: str

    def _canonical_payload(self) -> dict[str, str]:
        return {
            "token_id": self.token_id,
            "tenant": self.tenant,
            "issued_at": self.issued_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }

    def sign(self, secret: bytes) -> str:
        """HMAC-SHA256 signature of the canonical payload."""
        encoded = json.dumps(
            self._canonical_payload(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hmac.new(secret, encoded, hashlib.sha256).hexdigest()

    def is_expired(self, now: datetime | None = None) -> bool:
        """True when ``now`` has reached the token expiry."""
        return (now if now is not None else utcnow()) >= self.expires_at


# ---------------------------------------------------------------------------
# Registration request / registered agent
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegistrationRequest:
    """What an instance submits to register (plan §9.1).

    ``namespace`` / ``name`` / ``version`` identify the definition
    alongside its ``definition_digest``; ``protocols`` are the
    interaction protocols the instance speaks; ``locator`` is where it
    can be reached (``local://...`` or an ``https://`` URL);
    ``advertised_capabilities`` are claims, ``verified_capabilities``
    are the capabilities the Swarm has actually probed — only the
    latter ever satisfy discovery or admission.
    """

    tenant: str
    principal: str
    namespace: str
    name: str
    version: str
    definition_digest: str
    locator: str
    protocols: frozenset[str] = frozenset()
    advertised_capabilities: frozenset[Capability] = frozenset()
    verified_capabilities: frozenset[Capability] = frozenset()
    readiness: str = "ready"


@dataclass
class RegisteredAgent:
    """A live registration plus the registry-side facts about it.

    ``registration`` is the plan §6 record (lease, incarnation,
    readiness, advertised vs verified capabilities). ``load`` is the
    agent's current relative load in ``[0, 1]`` (0 = idle), used only
    for ranking after the hard filters. ``last_heartbeat`` records the
    most recent heartbeat; a registration whose lease expired is kept
    until pruned so its incarnation history survives re-registration.
    """

    registration: AgentRegistration
    namespace: str
    name: str
    version: str
    protocols: frozenset[str] = frozenset()
    load: float = 0.0
    last_heartbeat: datetime | None = None

    @property
    def id(self) -> str:
        """The registration id."""
        return self.registration.id

    @property
    def tenant(self) -> str:
        return self.registration.tenant

    @property
    def definition_digest(self) -> str:
        return self.registration.definition_digest

    @property
    def locator(self) -> str:
        return self.registration.locator

    def is_expired(self, now: datetime | None = None) -> bool:
        """True when the registration lease has passed."""
        return self.registration.is_expired(now)


@dataclass(frozen=True)
class DiscoveryQuery:
    """A capability-discovery query (plan §9.2).

    ``required_capabilities`` must all be *verified* on a candidate;
    ``desired_capabilities`` add ranking relevance without filtering;
    ``protocols`` must all be spoken by a candidate; ``requester`` is
    the principal asking, checked against the registry's per-tenant
    authorization map when one is configured.
    """

    tenant: str
    requester: str = ""
    required_capabilities: frozenset[Capability] = frozenset()
    desired_capabilities: frozenset[Capability] = frozenset()
    protocols: frozenset[str] = frozenset()
    definition_digest: str | None = None
    max_results: int = 10


@dataclass(frozen=True)
class DiscoveryCandidate:
    """One eligible discovery result, with its ranking inputs."""

    agent: RegisteredAgent
    relevance: int
    load: float


# ---------------------------------------------------------------------------
# Endpoint policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EndpointPolicy:
    """Which locators a registration may advertise (plan §9.2).

    Remote locators must use an allowed scheme (``https`` by default —
    plain ``http`` is refused) and must not name a blocked host.
    ``local://`` locators are in-process addresses and carry no host.
    """

    allowed_schemes: frozenset[str] = frozenset({"local", "https"})
    blocked_hosts: frozenset[str] = frozenset()

    def validate(self, locator: str) -> None:
        """Raise :class:`AdmissionError` unless ``locator`` is allowed."""
        scheme, sep, rest = locator.partition("://")
        if not sep or not scheme:
            raise AdmissionError(
                f"locator {locator!r} has no scheme; expected one of "
                f"{sorted(self.allowed_schemes)}"
            )
        if scheme not in self.allowed_schemes:
            raise AdmissionError(
                f"locator scheme {scheme!r} is not allowed; expected one "
                f"of {sorted(self.allowed_schemes)}"
            )
        if scheme != "local":
            host = rest.split("/", 1)[0].split("@")[-1].split(":")[0].lower()
            if host in self.blocked_hosts:
                raise AdmissionError(
                    f"locator host {host!r} is blocked by endpoint policy"
                )
            if not host:
                raise AdmissionError(
                    f"locator {locator!r} names no host"
                )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class Registry:
    """Authenticated registration, leases, and discovery (plan §9).

    The registry owns one secret (generated with
    :func:`secrets.token_bytes` when none is supplied) used only to
    sign and verify bootstrap tokens. It is thread-safe under an
    ``RLock``.
    """

    def __init__(
        self,
        secret: bytes | None = None,
        lease_seconds: int = _DEFAULT_LEASE_SECONDS,
        approved_definitions: frozenset[str] | set[str] | None = None,
        allowed_namespaces: frozenset[str] | set[str] | None = None,
        supported_protocols: frozenset[str] | set[str] | None = None,
        endpoint_policy: EndpointPolicy | None = None,
        tenant_principals: dict[str, frozenset[str]] | None = None,
        cache_ttl_seconds: int = _DEFAULT_CACHE_TTL_SECONDS,
    ) -> None:
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        self.lease_seconds = lease_seconds
        self.approved_definitions: frozenset[str] | None = (
            frozenset(approved_definitions) if approved_definitions is not None else None
        )
        self.allowed_namespaces: frozenset[str] | None = (
            frozenset(allowed_namespaces) if allowed_namespaces is not None else None
        )
        self.supported_protocols: frozenset[str] = frozenset(
            supported_protocols if supported_protocols is not None else {"research-report/v1"}
        )
        self.endpoint_policy = endpoint_policy or EndpointPolicy()
        self.tenant_principals = tenant_principals
        self.cache_ttl_seconds = cache_ttl_seconds
        self._lock = threading.RLock()
        self._agents: dict[str, RegisteredAgent] = {}
        self._consumed_bootstrap_tokens: set[str] = set()
        self._incarnations: dict[tuple[str, str, str, str], int] = {}
        self._discovery_cache: dict[str, tuple[datetime, list[DiscoveryCandidate]]] = {}

    # -- bootstrap ------------------------------------------------------

    def issue_bootstrap(
        self, tenant: str, ttl_seconds: int = _DEFAULT_BOOTSTRAP_TTL_SECONDS
    ) -> BootstrapToken:
        """Issue a short-lived, single-use bootstrap identity for ``tenant``."""
        now = utcnow()
        token = BootstrapToken(
            token_id=new_id("boot"),
            tenant=tenant,
            issued_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds),
            signature="",
        )
        signature = token.sign(self._secret)
        return BootstrapToken(
            token_id=token.token_id,
            tenant=token.tenant,
            issued_at=token.issued_at,
            expires_at=token.expires_at,
            signature=signature,
        )

    def verify_bootstrap(
        self, token: BootstrapToken, now: datetime | None = None
    ) -> None:
        """Raise :class:`AdmissionError` unless ``token`` is genuine.

        Checks, in order: the HMAC-SHA256 signature verifies under the
        registry secret (constant-time comparison), the token has not
        expired, and the token has not already been consumed.
        """
        expected = token.sign(self._secret)
        if not hmac.compare_digest(expected, token.signature):
            raise AdmissionError(
                f"bootstrap token {token.token_id} failed signature "
                "verification"
            )
        moment = now if now is not None else utcnow()
        if token.is_expired(moment):
            raise AdmissionError(
                f"bootstrap token {token.token_id} expired at "
                f"{token.expires_at.isoformat()}"
            )
        with self._lock:
            if token.token_id in self._consumed_bootstrap_tokens:
                raise AdmissionError(
                    f"bootstrap token {token.token_id} was already used"
                )

    # -- registration ---------------------------------------------------

    def register(
        self,
        token: BootstrapToken,
        request: RegistrationRequest,
        now: datetime | None = None,
    ) -> RegisteredAgent:
        """Admit a registration, or raise :class:`AdmissionError`.

        Admission checks, in order: the bootstrap token verifies and
        belongs to the request's tenant; the readiness value is known;
        the definition digest is approved (when an approval set is
        configured); the namespace is owned (when a namespace set is
        configured); every claimed protocol is supported; and the
        locator passes endpoint policy. A fresh registration id is
        issued; the incarnation is one more than the previous
        incarnation for the same (tenant, principal, definition,
        locator), so re-registration after expiry always bumps it.
        """
        moment = now if now is not None else utcnow()
        self.verify_bootstrap(token, moment)
        if token.tenant != request.tenant:
            raise AdmissionError(
                f"bootstrap token tenant {token.tenant!r} does not match "
                f"registration tenant {request.tenant!r}"
            )
        if request.readiness not in _READINESS_VALUES:
            raise AdmissionError(
                f"unknown readiness value {request.readiness!r}; expected "
                f"one of {sorted(_READINESS_VALUES)}"
            )
        if (
            self.approved_definitions is not None
            and request.definition_digest not in self.approved_definitions
        ):
            raise AdmissionError(
                f"definition digest {request.definition_digest!r} is not "
                "an approved definition"
            )
        if (
            self.allowed_namespaces is not None
            and request.namespace not in self.allowed_namespaces
        ):
            raise AdmissionError(
                f"namespace {request.namespace!r} is not owned by this "
                "registry"
            )
        unsupported = sorted(set(request.protocols) - self.supported_protocols)
        if unsupported:
            raise AdmissionError(
                "incompatible protocol profile(s): "
                + ", ".join(unsupported)
                + f"; supported: {sorted(self.supported_protocols)}"
            )
        self.endpoint_policy.validate(request.locator)
        with self._lock:
            self._consumed_bootstrap_tokens.add(token.token_id)
            key = (
                request.tenant,
                request.principal,
                request.definition_digest,
                request.locator,
            )
            incarnation = self._incarnations.get(key, 0) + 1
            self._incarnations[key] = incarnation
            registration = AgentRegistration(
                id=new_id("reg"),
                tenant=request.tenant,
                principal=request.principal,
                definition_digest=request.definition_digest,
                locator=request.locator,
                advertised_capabilities=frozenset(request.advertised_capabilities),
                verified_capabilities=frozenset(request.verified_capabilities),
                incarnation=incarnation,
                readiness=request.readiness,
                lease_expiry=moment + timedelta(seconds=self.lease_seconds),
            )
            agent = RegisteredAgent(
                registration=registration,
                namespace=request.namespace,
                name=request.name,
                version=request.version,
                protocols=frozenset(request.protocols),
                load=0.0,
                last_heartbeat=moment,
            )
            self._agents[registration.id] = agent
            self._discovery_cache.clear()
            return agent

    def get(self, registration_id: str) -> RegisteredAgent | None:
        """The registered agent, or ``None`` when unknown."""
        with self._lock:
            return self._agents.get(registration_id)

    def list_registrations(
        self, tenant: str | None = None, now: datetime | None = None
    ) -> list[RegisteredAgent]:
        """All live (unexpired) registrations, optionally for one tenant."""
        moment = now if now is not None else utcnow()
        with self._lock:
            return [
                agent
                for agent in self._agents.values()
                if not agent.is_expired(moment)
                and (tenant is None or agent.tenant == tenant)
            ]

    def has_live_registration(
        self,
        definition_digest: str,
        tenant: str,
        now: datetime | None = None,
    ) -> bool:
        """True when a live, ready registration exists for the digest.

        This is the hook the policy engine uses: delegation to a
        definition with no live registration is refused. Only
        *verified* capabilities matter for discovery, but liveness
        itself is lease + readiness, not a capability claim.
        """
        moment = now if now is not None else utcnow()
        with self._lock:
            return any(
                agent.definition_digest == definition_digest
                and agent.tenant == tenant
                and agent.registration.readiness == "ready"
                and not agent.is_expired(moment)
                for agent in self._agents.values()
            )

    # -- leases: renewal, heartbeat, fencing ----------------------------

    def renew(
        self, registration_id: str, now: datetime | None = None
    ) -> RegisteredAgent:
        """Extend a live lease; renewing an expired lease is refused.

        A refused renewal must re-register instead, which bumps the
        incarnation — an expired incarnation can never be revived.
        """
        moment = now if now is not None else utcnow()
        with self._lock:
            agent = self._agents.get(registration_id)
            if agent is None:
                raise AdmissionError(
                    f"unknown registration {registration_id}"
                )
            if agent.is_expired(moment):
                raise AdmissionError(
                    f"registration {registration_id} lease expired at "
                    f"{agent.registration.lease_expiry}; re-register "
                    "instead of renewing"
                )
            agent.registration.lease_expiry = moment + timedelta(
                seconds=self.lease_seconds
            )
            agent.last_heartbeat = moment
            self._discovery_cache.clear()
            return agent

    def heartbeat(
        self,
        registration_id: str,
        readiness: str,
        load: float | None = None,
        now: datetime | None = None,
    ) -> RegisteredAgent:
        """Renew the lease and publish readiness (and load, when given).

        A heartbeat establishes liveness, not correctness: it never
        changes verified capabilities. Heartbeating an expired or
        unknown registration raises :class:`AdmissionError`.
        """
        if readiness not in _READINESS_VALUES:
            raise AdmissionError(
                f"unknown readiness value {readiness!r}; expected one of "
                f"{sorted(_READINESS_VALUES)}"
            )
        moment = now if now is not None else utcnow()
        agent = self.renew(registration_id, moment)
        with self._lock:
            agent.registration.readiness = readiness
            if load is not None:
                if not 0.0 <= load <= 1.0:
                    raise AdmissionError(
                        f"load must be in [0, 1], got {load}"
                    )
                agent.load = load
            self._discovery_cache.clear()
            return agent

    def check_commit_allowed(
        self, registration_id: str, now: datetime | None = None
    ) -> None:
        """Raise :class:`AdmissionError` unless the registration may commit.

        Fencing at the commit gate: an expired or unknown registration
        cannot commit state, even though it may still have tasks in
        flight. Discovery exclusion alone does not revoke access.
        """
        moment = now if now is not None else utcnow()
        with self._lock:
            agent = self._agents.get(registration_id)
        if agent is None:
            raise AdmissionError(
                f"unknown registration {registration_id}: commits fenced"
            )
        if agent.is_expired(moment):
            raise AdmissionError(
                f"registration {registration_id} lease expired at "
                f"{agent.registration.lease_expiry}; commits fenced"
            )
        if agent.registration.readiness != "ready":
            raise AdmissionError(
                f"registration {registration_id} is not ready "
                f"({agent.registration.readiness}); commits fenced"
            )

    def prune_expired(self, now: datetime | None = None) -> int:
        """Drop expired registrations; returns how many were dropped.

        Incarnation counters are kept, so a later re-registration
        still bumps the incarnation past the pruned one.
        """
        moment = now if now is not None else utcnow()
        with self._lock:
            expired = [
                registration_id
                for registration_id, agent in self._agents.items()
                if agent.is_expired(moment)
            ]
            for registration_id in expired:
                del self._agents[registration_id]
            if expired:
                self._discovery_cache.clear()
            return len(expired)

    # -- discovery ------------------------------------------------------

    def discover(
        self, query: DiscoveryQuery, now: datetime | None = None
    ) -> list[DiscoveryCandidate]:
        """Return eligible candidates, ranked; hard filters first.

        Hard filters (all applied before any ranking): the requester
        must be authorized for the tenant (when a per-tenant
        authorization map is configured); the candidate's tenant must
        match; its definition must be approved; it must be ready; its
        lease must be live; its locator must pass endpoint policy; it
        must speak every protocol the query requires; and every
        required capability must be *verified* (advertised claims do
        not count). Eligible candidates are then ranked by capability
        relevance (verified capabilities matching the desired set,
        required ones included) ascending load, then registration id
        for determinism. Results are cached, but a cache entry never
        outlives the shortest lease among the candidates it holds.
        """
        moment = now if now is not None else utcnow()
        cache_key = canonical_digest(
            {
                "tenant": query.tenant,
                "requester": query.requester,
                "required": sorted(c.value for c in query.required_capabilities),
                "desired": sorted(c.value for c in query.desired_capabilities),
                "protocols": sorted(query.protocols),
                "definition_digest": query.definition_digest,
                "max_results": query.max_results,
            }
        )
        with self._lock:
            cached = self._discovery_cache.get(cache_key)
            if cached is not None:
                expires_at, candidates = cached
                if moment < expires_at:
                    # Re-check lease validity on the way out: a cache
                    # entry is never trusted past a lease, even if its
                    # own expiry has not been reached.
                    live = [
                        candidate
                        for candidate in candidates
                        if not candidate.agent.is_expired(moment)
                    ]
                    if len(live) == len(candidates):
                        return list(candidates)
                    return live
                del self._discovery_cache[cache_key]
        candidates = self._discover_uncached(query, moment)
        with self._lock:
            if candidates:
                shortest_lease = min(
                    (
                        candidate.agent.registration.lease_expiry
                        for candidate in candidates
                        if candidate.agent.registration.lease_expiry is not None
                    ),
                    default=None,
                )
                entry_expiry = moment + timedelta(seconds=self.cache_ttl_seconds)
                if shortest_lease is not None and shortest_lease < entry_expiry:
                    entry_expiry = shortest_lease
                self._discovery_cache[cache_key] = (entry_expiry, candidates)
        return list(candidates)

    def _discover_uncached(
        self, query: DiscoveryQuery, moment: datetime
    ) -> list[DiscoveryCandidate]:
        if (
            self.tenant_principals is not None
            and query.requester not in self.tenant_principals.get(query.tenant, frozenset())
        ):
            return []
        eligible: list[DiscoveryCandidate] = []
        with self._lock:
            agents = list(self._agents.values())
        for agent in agents:
            registration = agent.registration
            if registration.tenant != query.tenant:
                continue
            if (
                self.approved_definitions is not None
                and registration.definition_digest not in self.approved_definitions
            ):
                continue
            if registration.readiness != "ready":
                continue
            if registration.is_expired(moment):
                continue
            try:
                self.endpoint_policy.validate(registration.locator)
            except AdmissionError:
                continue
            if query.definition_digest is not None and (
                registration.definition_digest != query.definition_digest
            ):
                continue
            if not set(query.protocols) <= set(agent.protocols):
                continue
            verified = set(registration.verified_capabilities)
            if not set(query.required_capabilities) <= verified:
                continue
            desired = set(query.required_capabilities) | set(
                query.desired_capabilities
            )
            relevance = len(verified & desired)
            eligible.append(
                DiscoveryCandidate(agent=agent, relevance=relevance, load=agent.load)
            )
        eligible.sort(key=lambda c: (-c.relevance, c.load, c.agent.id))
        return eligible[: max(0, query.max_results)]

    # -- snapshots (CLI inspection) --------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Plain-JSON view of every registration (live and expired)."""
        with self._lock:
            agents = list(self._agents.values())
        return {
            "registrations": [
                _agent_to_snapshot(agent) for agent in agents
            ]
        }

    def dump_snapshot(self, path: str | Path) -> Path:
        """Write :meth:`snapshot` as JSON to ``path``; returns the path."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.snapshot(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return target


def _agent_to_snapshot(agent: RegisteredAgent) -> dict[str, Any]:
    registration = agent.registration
    return {
        "id": registration.id,
        "tenant": registration.tenant,
        "principal": registration.principal,
        "namespace": agent.namespace,
        "name": agent.name,
        "version": agent.version,
        "definition_digest": registration.definition_digest,
        "locator": registration.locator,
        "advertised_capabilities": sorted(
            c.value for c in registration.advertised_capabilities
        ),
        "verified_capabilities": sorted(
            c.value for c in registration.verified_capabilities
        ),
        "incarnation": registration.incarnation,
        "readiness": registration.readiness,
        "lease_expiry": (
            registration.lease_expiry.isoformat()
            if registration.lease_expiry is not None
            else None
        ),
        "protocols": sorted(agent.protocols),
        "load": agent.load,
        "last_heartbeat": (
            agent.last_heartbeat.isoformat()
            if agent.last_heartbeat is not None
            else None
        ),
    }


def load_registry_snapshot(path: str | Path) -> list[dict[str, Any]]:
    """Read a snapshot written by :meth:`Registry.dump_snapshot`.

    Returns the list of registration dicts. The snapshot carries no
    secret, so it is read-only inspection data, never admission input.
    """
    with Path(path).open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not isinstance(
        data.get("registrations"), list
    ):
        raise AdmissionError(
            f"registry snapshot {path} is not a registry snapshot file"
        )
    return list(data["registrations"])
