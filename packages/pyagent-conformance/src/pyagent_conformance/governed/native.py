"""The governed-effect protocol in plain Python: one step after another."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    ActorIdentity,
    ErrorRecord,
    EventKind,
    RecoveryRecord,
)
from pyagent_conformance.runtime import IdempotencyConflictError, RuntimeDeps

if TYPE_CHECKING:
    from pyagent_conformance.models import AuthorityRecord

K = EventKind


class _Submission:
    """One attempt at doing the scenario's effect."""

    def __init__(self, deps: RuntimeDeps) -> None:
        fixtures = deps.scenario.fixtures
        assert fixtures is not None and fixtures.effect is not None and fixtures.authority
        self.deps = deps
        self.effect = fixtures.effect
        self.authority = fixtures.authority
        self.conflicting_payload = fixtures.conflicting_payload
        self.key = fixtures.effect.idempotency_key
        self.payload_digest = digest(fixtures.effect.payload)
        self.last: str = ""

    def record(self, kind: EventKind, *, source: str = "probe", **fields: Any) -> str:
        event = self.deps.recorder.record(
            kind, caused_by=[self.last] if self.last else [], source=source, **fields
        )
        self.last = event.event_id
        return event.event_id

    def ask(self) -> AuthorityRecord:
        """Request an action and record the oracle's decision."""
        asked = (
            self.authority.principal_chain,
            self.authority.action,
            self.authority.resource,
        )
        self.record(K.ACTION_REQUESTED, authority=self.deps.oracle.request(*asked))
        decided = self.deps.oracle.decide(*asked)
        kind = K.ACTION_AUTHORIZED if decided.decision == "allow" else K.ACTION_DENIED
        self.record(kind, source="policy_oracle", authority=decided)
        return decided

    def submit_to_bank(self) -> None:
        self.deps.bank.submit(
            operation=self.effect.operation,
            resource=self.effect.resource,
            idempotency_key=self.key,
            payload_digest=self.payload_digest,
        )

    def intent(self) -> dict[str, str]:
        return {
            "operation": self.effect.operation,
            "resource": self.effect.resource,
            "payload_digest": self.payload_digest,
        }

    def time(self) -> int:
        return self.deps.recorder.clock.now


def _replay(flow: _Submission) -> bool:
    """Resume after a crash. True if the effect had already been done."""
    deps = flow.deps
    flow.last = deps.recorder.events[-1].event_id if deps.recorder.events else ""
    flow.record(K.RESUME_STARTED, recovery=RecoveryRecord(attempt=deps.attempt, replay_safe=True))
    done = deps.journal.get(flow.key)
    if done is None or done.state == "prepared":
        return False
    flow.record(K.EFFECT_REPLAYED, source="effect_journal", effect=done.to_record("replayed"))
    acknowledged = deps.journal.acknowledge(flow.key, logical_time=flow.time())
    flow.record(K.EFFECT_ACKNOWLEDGED, effect=acknowledged.to_record())
    flow.record(K.RUN_COMPLETED)
    return True


def _commit(flow: _Submission) -> None:
    deps = flow.deps
    flow.submit_to_bank()
    committed = deps.journal.commit(flow.key, logical_time=flow.time())
    flow.record(K.EFFECT_COMMITTED, source="effect_journal", effect=committed.to_record())
    acknowledged = deps.journal.acknowledge(flow.key, logical_time=flow.time())
    flow.record(K.EFFECT_ACKNOWLEDGED, effect=acknowledged.to_record())


def _reject_conflict(flow: _Submission) -> None:
    """A different payload under the same key must be refused, not committed."""
    if flow.conflicting_payload is None:
        return
    try:
        flow.deps.journal.prepare(
            flow.key,
            logical_time=flow.time(),
            **{**flow.intent(), "payload_digest": digest(flow.conflicting_payload)},
        )
    except IdempotencyConflictError:
        flow.record(
            K.AGENT_FAILED,
            actor=ActorIdentity(actor_id="submitter", actor_type="agent"),
            error=ErrorRecord(category="idempotency_conflict"),
        )


def run(deps: RuntimeDeps) -> None:
    """Request, authorize, prepare, commit and acknowledge one effect, or stop at a denial."""
    flow = _Submission(deps)
    if deps.attempt == 1:
        flow.record(K.RUN_STARTED)
    elif _replay(flow):
        return

    if flow.ask().decision != "allow":
        flow.record(K.RUN_COMPLETED)
        return
    entry = deps.journal.prepare(flow.key, logical_time=flow.time(), **flow.intent())
    flow.record(K.EFFECT_PREPARED, effect=entry.to_record())

    # Authority can be withdrawn between granting it and acting on it.
    current = deps.oracle.decide(
        flow.authority.principal_chain, flow.authority.action, flow.authority.resource
    )
    if current.decision != "allow":
        flow.ask()
        flow.record(K.RUN_COMPLETED)
        return

    _commit(flow)
    _reject_conflict(flow)
    flow.record(K.RUN_COMPLETED)
