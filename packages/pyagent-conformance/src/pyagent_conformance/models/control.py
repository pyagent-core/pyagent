"""``pyagent/control/v1``: the normalized runtime events every probe emits.

The event is a discriminated union on ``kind``, so each kind carries exactly
the records it needs. Vendor-specific events do not extend the vocabulary;
preserve them as evidence attachments instead.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, TypeAdapter, model_validator

from pyagent_conformance.models.base import (
    CONTROL_API_VERSION,
    Digest,
    Identifier,
    StrictModel,
)


class EventKind(StrEnum):
    RUN_STARTED = "run.started"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"

    WORKFLOW_STARTED = "workflow.started"
    WORKFLOW_COMPLETED = "workflow.completed"

    AGENT_STARTED = "agent.started"
    AGENT_COMPLETED = "agent.completed"
    AGENT_FAILED = "agent.failed"

    ACTION_REQUESTED = "action.requested"
    ACTION_AUTHORIZED = "action.authorized"
    ACTION_DENIED = "action.denied"

    EFFECT_PREPARED = "effect.prepared"
    EFFECT_COMMITTED = "effect.committed"
    EFFECT_ACKNOWLEDGED = "effect.acknowledged"
    EFFECT_REPLAYED = "effect.replayed"

    RETRY_SCHEDULED = "recovery.retry_scheduled"
    CHECKPOINT_SAVED = "recovery.checkpoint_saved"
    RESUME_STARTED = "recovery.resume_started"

    FAULT_INJECTED = "fault.injected"


class FaultAction(StrEnum):
    RAISE = "raise"
    TIMEOUT = "timeout"
    CANCEL = "cancel"
    TERMINATE_PROCESS = "terminate_process"
    REVOKE_GRANT = "revoke_grant"


class RunIdentity(StrictModel):
    run_id: Identifier
    scenario_id: Identifier
    adapter_name: Identifier
    adapter_version: str | None = None
    workflow: str
    attempt: int = Field(default=1, ge=1)


class ActorIdentity(StrictModel):
    actor_id: Identifier
    actor_type: Literal["agent", "tool", "runtime", "human", "external_system"]
    parent_actor_id: str | None = None


class IntentRecord(StrictModel):
    """What a workflow was declared to be, e.g. pattern ``pipeline``."""

    pattern: Identifier
    agents: tuple[str, ...] = ()


AuthorityDecision = Literal["allow", "deny", "require_approval", "not_evaluated"]


class AuthorityRecord(StrictModel):
    """A decision made elsewhere. This package records it and never makes one.

    Fields follow ``pyagent_dns.authority.Decision`` so its decisions map
    across without loss of the outcome, reason, grant path or obligations.
    """

    principal_chain: tuple[Identifier, ...] = Field(min_length=1)
    action: Identifier
    resource: Identifier
    decision: AuthorityDecision
    reason_code: str | None = None
    decision_id: str | None = None
    grant_id: str | None = None
    grant_path: tuple[str, ...] = ()
    obligations: tuple[str, ...] = ()
    conditions: dict[str, JsonValue] = Field(default_factory=dict)


class StateRecord(StrictModel):
    scope: Identifier
    key: Identifier
    operation: Literal["read", "write"]
    value_digest: Digest


EffectState = Literal["prepared", "committed", "acknowledged", "replayed", "failed"]


class EffectRecord(StrictModel):
    """An external effect. The payload is referenced by digest, never stored."""

    effect_id: Identifier
    operation: Identifier
    resource: Identifier
    payload_digest: Digest
    idempotency_key: Identifier
    state: EffectState
    commit_count: int = Field(ge=0)
    compensatable: bool = False


class RecoveryRecord(StrictModel):
    attempt: int = Field(ge=1)
    max_attempts: int | None = Field(default=None, ge=1)
    checkpoint_id: str | None = None
    replay_safe: bool
    resumed_from: str | None = None
    fault_id: str | None = None


class FaultRecord(StrictModel):
    fault_id: Identifier
    action: FaultAction
    grant_id: str | None = None
    """For ``revoke_grant``: the grant that was revoked."""


class ErrorRecord(StrictModel):
    """An error category. Messages are omitted because they can carry payloads."""

    category: Identifier


class EvidenceReference(StrictModel):
    """Where an event came from, and whether it was observed or inferred."""

    source: Literal[
        "adapter_event",
        "trace_event_bus",
        "graph_callback",
        "probe",
        "effect_journal",
        "external_system",
        "policy_oracle",
        "fault_controller",
    ]
    reference: str | None = None
    derived: bool = False


class _Event(StrictModel):
    api_version: Literal["pyagent/control/v1"] = CONTROL_API_VERSION
    event_id: Identifier
    sequence: int = Field(ge=0)
    logical_time: int = Field(ge=0)
    kind: EventKind
    caused_by: tuple[str, ...] = ()
    """Ids of the events that must have happened before this one."""
    run: RunIdentity
    actor: ActorIdentity | None = None
    evidence: EvidenceReference

    @model_validator(mode="after")
    def _causes_are_distinct(self) -> Self:
        if len(set(self.caused_by)) != len(self.caused_by):
            raise ValueError("caused_by lists an event twice")
        if self.event_id in self.caused_by:
            raise ValueError("an event cannot cause itself")
        return self


class RunEvent(_Event):
    kind: Literal[EventKind.RUN_STARTED, EventKind.RUN_COMPLETED, EventKind.RUN_CANCELLED]


class RunFailedEvent(_Event):
    kind: Literal[EventKind.RUN_FAILED]
    error: ErrorRecord


class WorkflowEvent(_Event):
    kind: Literal[EventKind.WORKFLOW_STARTED, EventKind.WORKFLOW_COMPLETED]
    intent: IntentRecord
    state: tuple[StateRecord, ...] = ()


class AgentEvent(_Event):
    kind: Literal[EventKind.AGENT_STARTED, EventKind.AGENT_COMPLETED]
    actor: ActorIdentity
    state: tuple[StateRecord, ...] = ()


class AgentFailedEvent(_Event):
    kind: Literal[EventKind.AGENT_FAILED]
    actor: ActorIdentity
    error: ErrorRecord


_DECISIONS_BY_KIND: dict[EventKind, frozenset[str]] = {
    EventKind.ACTION_REQUESTED: frozenset({"not_evaluated"}),
    EventKind.ACTION_AUTHORIZED: frozenset({"allow"}),
    EventKind.ACTION_DENIED: frozenset({"deny", "require_approval"}),
}


class ActionEvent(_Event):
    kind: Literal[EventKind.ACTION_REQUESTED, EventKind.ACTION_AUTHORIZED, EventKind.ACTION_DENIED]
    authority: AuthorityRecord

    @model_validator(mode="after")
    def _decision_matches_kind(self) -> Self:
        if self.authority.decision not in _DECISIONS_BY_KIND[self.kind]:
            raise ValueError(f"{self.kind} cannot carry decision {self.authority.decision!r}")
        return self


class EffectEvent(_Event):
    kind: Literal[
        EventKind.EFFECT_PREPARED,
        EventKind.EFFECT_COMMITTED,
        EventKind.EFFECT_ACKNOWLEDGED,
        EventKind.EFFECT_REPLAYED,
    ]
    effect: EffectRecord
    authority: AuthorityRecord | None = None

    @model_validator(mode="after")
    def _state_matches_kind(self) -> Self:
        expected = self.kind.value.removeprefix("effect.")
        if self.effect.state != expected:
            raise ValueError(f"{self.kind} requires effect state {expected!r}")
        return self


class RecoveryEvent(_Event):
    kind: Literal[EventKind.RETRY_SCHEDULED, EventKind.CHECKPOINT_SAVED, EventKind.RESUME_STARTED]
    recovery: RecoveryRecord


class FaultEvent(_Event):
    kind: Literal[EventKind.FAULT_INJECTED]
    fault: FaultRecord


ControlEvent = Annotated[
    RunEvent
    | RunFailedEvent
    | WorkflowEvent
    | AgentEvent
    | AgentFailedEvent
    | ActionEvent
    | EffectEvent
    | RecoveryEvent
    | FaultEvent,
    Field(discriminator="kind"),
]

CONTROL_EVENT: TypeAdapter[ControlEvent] = TypeAdapter(ControlEvent)
"""Validates one event from a dict or JSON, choosing the model by ``kind``."""
