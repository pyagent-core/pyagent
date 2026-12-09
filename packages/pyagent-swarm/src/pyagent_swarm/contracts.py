"""Core contracts for PyAgent Swarm (component A).

Distribution name: ``pyagent-swarm``, import namespace ``pyagent_swarm``,
version 0.1.0.

NOTE: renamed Dec 2, 2026 from ``pyagent-mesh`` — that PyPI name is
taken (``pyagentmesh`` 0.0.3, Epsilla's AgentMesh). ``pyagent-swarm``
was checked Dec 2, 2026 and no PyPI project was found for it; it is
not reserved, so re-check before publication.

Implements plan section 6 (contracts): task/attempt/settlement/effect
state machines, capability advertisement, agent/run/task records,
usage receipts, effect intents, and the canonical digest helpers that
every other Swarm component builds on.

Standard library only. Python 3.11+.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

__all__ = [
    "A2A_UNSUPPORTED",
    "CHECKPOINT_RESUME_UNSUPPORTED",
    "DEEPAGENTS_NOT_INSTALLED",
    "MCP_UNSUPPORTED",
    "REMOTE_DELEGATION_UNSUPPORTED",
    "SPAWN_CONTROL_UNSUPPORTED",
    "TOOL_ADMISSION_UNSUPPORTED",
    "USAGE_ACCOUNTING_UNSUPPORTED",
    "AdmissionError",
    "AgentDefinition",
    "AgentInstance",
    "AgentRegistration",
    "Artifact",
    "AttemptState",
    "BudgetError",
    "Capability",
    "ChildLimits",
    "EffectIntent",
    "EffectStatus",
    "IdempotencyConflict",
    "MessageEnvelope",
    "ProtocolError",
    "Run",
    "RunLimits",
    "SettlementStatus",
    "SwarmError",
    "Task",
    "TaskAttempt",
    "TaskHandle",
    "TaskResult",
    "TaskSpec",
    "TaskState",
    "UnsupportedCapabilityError",
    "UsageReceipt",
    "canonical_digest",
    "new_id",
    "utcnow",
]


# ---------------------------------------------------------------------------
# State machines (plan section 6)
# ---------------------------------------------------------------------------


class TaskState(StrEnum):
    PENDING = "pending"
    ADMITTED = "admitted"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    IN_DOUBT = "in_doubt"


class AttemptState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    FENCED = "fenced"


class SettlementStatus(StrEnum):
    PENDING = "pending"
    SETTLED = "settled"
    RECONCILING = "reconciling"
    DISPUTED = "disputed"


class EffectStatus(StrEnum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    ACKNOWLEDGED = "acknowledged"
    IN_DOUBT = "in_doubt"
    COMPENSATED = "compensated"
    FAILED = "failed"


class Capability(StrEnum):
    """Capabilities an agent backend may advertise or verify (plan §6)."""

    SPAWN_ADMISSION = "spawn_admission"
    TOOL_ADMISSION = "tool_admission"
    USAGE_ACCOUNTING = "usage_accounting"
    CHECKPOINT_RESUME = "checkpoint_resume"
    COOPERATIVE_CANCEL = "cooperative_cancel"
    WORKER_TERMINATION = "worker_termination"
    EXECUTION_FENCING = "execution_fencing"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SwarmError(Exception):
    """Base error for all PyAgent Swarm failures."""


class AdmissionError(SwarmError):
    """A spawn, tool, or policy admission was refused."""


class BudgetError(AdmissionError):
    """An admission was refused because a run budget would be exceeded."""


class ProtocolError(SwarmError):
    """A protocol, lifecycle, or message-envelope rule was violated."""


class IdempotencyConflict(SwarmError):  # noqa: N818 — name follows the plan's §11 wording
    """A request reused an idempotency key with a different payload.

    ``existing_id`` identifies the task/operation already recorded under
    that key; ``message`` explains the mismatch.
    """

    def __init__(self, existing_id: str, message: str = "") -> None:
        self.existing_id = existing_id
        self.message = message or (f"idempotency conflict with existing operation {existing_id}")
        super().__init__(self.message)


class UnsupportedCapabilityError(SwarmError):
    """A backend does not support a capability the Swarm requires."""

    def __init__(
        self,
        diagnostic_code: str,
        capability: str | None = None,
        message: str = "",
    ) -> None:
        self.diagnostic_code = diagnostic_code
        self.capability = capability
        self.message = message or (
            f"unsupported capability: {diagnostic_code}"
            + (f" ({capability})" if capability else "")
        )
        super().__init__(self.message)


# Diagnostic codes for unsupported capabilities / missing integrations.
SPAWN_CONTROL_UNSUPPORTED = "spawn_control_unsupported"
TOOL_ADMISSION_UNSUPPORTED = "tool_admission_unsupported"
USAGE_ACCOUNTING_UNSUPPORTED = "usage_accounting_unsupported"
CHECKPOINT_RESUME_UNSUPPORTED = "checkpoint_resume_unsupported"
DEEPAGENTS_NOT_INSTALLED = "deepagents_not_installed"
A2A_UNSUPPORTED = "a2a_unsupported"
MCP_UNSUPPORTED = "mcp_unsupported"
REMOTE_DELEGATION_UNSUPPORTED = "remote_delegation_unsupported"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def canonical_digest(payload: dict[str, Any]) -> str:
    """SHA-256 hex digest of ``payload`` as canonical JSON.

    Canonical form: keys sorted, ``separators=(",", ":")``. Two dicts
    with the same content in any key order produce the same digest.
    """
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def new_id(prefix: str) -> str:
    """Return ``"<prefix>_<12 hex chars>"`` from a fresh UUID4."""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentDefinition:
    """Immutable definition of an agent: identity, code, tools, protocols.

    Frozen: a definition's digest is part of its identity, so no field
    may change after creation. Use :meth:`create` so the digest is
    always computed from the same canonical payload.
    """

    namespace: str
    name: str
    version: str
    digest: str
    backend: str
    instructions: str
    tools: tuple[str, ...] = ()
    protocols: tuple[str, ...] = ()
    schemas: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def compute_digest(
        cls,
        namespace: str,
        name: str,
        version: str,
        instructions: str,
        tools: tuple[str, ...] | list[str],
        protocols: tuple[str, ...] | list[str],
    ) -> str:
        """SHA-256 digest of the canonical definition payload."""
        return canonical_digest(
            {
                "namespace": namespace,
                "name": name,
                "version": version,
                "instructions": instructions,
                "tools": sorted(tools),
                "protocols": sorted(protocols),
            }
        )

    @classmethod
    def create(
        cls,
        namespace: str,
        name: str,
        version: str,
        backend: str,
        instructions: str,
        tools: tuple[str, ...] | list[str] = (),
        protocols: tuple[str, ...] | list[str] = (),
        schemas: dict[str, Any] | None = None,
    ) -> AgentDefinition:
        """Create a definition with its digest computed from its content."""
        tools_tuple = tuple(tools)
        protocols_tuple = tuple(protocols)
        return cls(
            namespace=namespace,
            name=name,
            version=version,
            digest=cls.compute_digest(
                namespace, name, version, instructions, tools_tuple, protocols_tuple
            ),
            backend=backend,
            instructions=instructions,
            tools=tools_tuple,
            protocols=protocols_tuple,
            schemas=dict(schemas) if schemas is not None else {},
        )


@dataclass
class AgentRegistration:
    """A live agent's registration with the Swarm (plan §6).

    ``advertised_capabilities`` are what the agent claims;
    ``verified_capabilities`` are what the Swarm has actually probed.
    Only verified capabilities may be relied on for admission.
    """

    id: str
    tenant: str
    principal: str
    definition_digest: str
    locator: str
    advertised_capabilities: frozenset[Capability] = frozenset()
    verified_capabilities: frozenset[Capability] = frozenset()
    incarnation: int = 1
    readiness: str = "ready"
    lease_expiry: datetime | None = None

    def is_expired(self, now: datetime | None = None) -> bool:
        """True when the registration lease has passed (or has no lease)."""
        if self.lease_expiry is None:
            return False
        return (now if now is not None else utcnow()) >= self.lease_expiry


@dataclass
class AgentInstance:
    """One running instance of a registered agent."""

    id: str
    registration_id: str
    definition_digest: str
    environment: str = "default"
    backend_handle: str = ""
    state: str = "running"


# ---------------------------------------------------------------------------
# Runs, limits, tasks
# ---------------------------------------------------------------------------


@dataclass
class RunLimits:
    """Root-run budgets (plan §8). Every child reservation draws on these."""

    total_tokens: int = 100000
    max_descendants: int = 12
    max_active_executions: int = 4
    max_attempts_per_task: int = 2
    max_depth: int = 3
    total_cost_minor: int = 100000
    deadline_seconds: int = 600


@dataclass
class ChildLimits:
    """Per-child budgets. A child may never exceed its parent's limits."""

    max_tokens: int = 20000
    max_tool_calls: int = 10
    max_messages: int = 50
    max_attempts: int = 2
    deadline_seconds: int | None = None
    #: Cost cap in minor units; reserved at admission when set.
    max_cost_minor: int | None = None


@dataclass
class Run:
    """A root run: one tenant, one plan, one policy, one budget."""

    id: str
    tenant: str
    principal: str
    root_task_id: str | None = None
    plan_digest: str = ""
    policy_digest: str = ""
    limits: RunLimits = field(default_factory=RunLimits)
    deadline: datetime | None = None
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class Task:
    """A unit of work in a run. State changes go through TaskLifecycle."""

    id: str
    run_id: str
    parent_id: str | None = None
    tenant: str = ""
    definition: str = ""
    input_digest: str = ""
    target: str = ""
    protocol: str = ""
    state: TaskState = TaskState.PENDING
    state_version: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None
    depth: int = 0
    owner: str = ""
    idempotency_key: str | None = None
    #: The admitted limits, kept so a restart can rebuild the ledger.
    max_tokens: int = 0
    max_cost_minor: int | None = None
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class TaskAttempt:
    """One execution attempt of a task, fenced by its tokens.

    ``fencing_token`` is monotonic per task: a stale token means the
    attempt has been fenced and must not mutate task state.
    """

    id: str
    task_id: str
    attempt_number: int = 1
    lease_token: str = ""
    fencing_token: str = ""
    backend_id: str = ""
    checkpoint_ref: str | None = None
    state: AttemptState = AttemptState.PENDING
    outcome: str | None = None


@dataclass
class MessageEnvelope:
    """Envelope for every inter-agent message (plan §10)."""

    envelope_version: str = "1"
    message_id: str = field(default_factory=lambda: new_id("msg"))
    run_id: str = ""
    task_id: str = ""
    conversation_id: str = ""
    sender: str = ""
    recipient: str = ""
    protocol_id: str = ""
    protocol_version: str = "1"
    kind: str = ""
    correlation_id: str | None = None
    causation_id: str | None = None
    sequence: int = 0
    artifact_refs: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)
    deadline: datetime | None = None


@dataclass
class Artifact:
    """A content-addressed blob produced or consumed by a task."""

    id: str
    digest: str = ""
    media_type: str = "application/octet-stream"
    size_bytes: int = 0
    owner_tenant: str = ""
    access_policy: str = "private"
    provenance: dict[str, Any] = field(default_factory=dict)
    retention_days: int = 30


@dataclass
class UsageReceipt:
    """Provider usage for one operation, priced for settlement (plan §8)."""

    id: str
    operation_id: str = ""
    attempt_id: str = ""
    task_id: str = ""
    provider: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    price_minor: int = 0
    currency: str = "USD"
    settlement_status: SettlementStatus = SettlementStatus.PENDING


@dataclass
class EffectIntent:
    """An intended side effect: recorded before dispatch, settled after.

    The ``input_digest`` + ``idempotency`` discipline is what makes an
    effect safe to retry: a redispatch with the same digest must not
    execute twice.
    """

    id: str
    operation_id: str = ""
    task_id: str = ""
    input_digest: str = ""
    authorization_ref: str = ""
    status: EffectStatus = EffectStatus.PENDING
    destination: str = ""
    result: str | None = None


@dataclass(frozen=True)
class TaskHandle:
    """Opaque, immutable handle a caller uses to refer to a task."""

    task_id: str
    run_id: str
    tenant: str


@dataclass
class TaskSpec:
    """What a caller asks for when spawning a task."""

    input: dict[str, Any] = field(default_factory=dict)
    protocol: str = ""
    definition: str = ""


@dataclass
class TaskResult:
    """The completed output of a task, with its evidence trail."""

    task_id: str
    status: TaskState = TaskState.SUCCEEDED
    summary: str = ""
    sources: list[str] = field(default_factory=list)
    output: dict[str, Any] = field(default_factory=dict)
    usage_receipt_ids: list[str] = field(default_factory=list)
