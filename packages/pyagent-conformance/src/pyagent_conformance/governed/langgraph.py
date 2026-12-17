"""The governed-effect protocol as a LangGraph ``StateGraph``.

request_action -> authorize -> prepare_effect -> commit_effect -> acknowledge ->
complete, with a resume branch that replays an effect already done. Written
independently of ``native``: it shares the fixtures and nothing else.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    ActorIdentity,
    ErrorRecord,
    EventKind,
    RecoveryRecord,
)
from pyagent_conformance.runtime import IdempotencyConflictError, RuntimeDeps

K = EventKind


class _State(TypedDict):
    cause: str
    """Id of the event the next one follows."""
    allowed: bool
    revoked: bool


def _build(deps: RuntimeDeps) -> Any:
    fixtures = deps.scenario.fixtures
    assert fixtures is not None and fixtures.effect is not None and fixtures.authority
    effect, authority = fixtures.effect, fixtures.authority
    key = effect.idempotency_key
    payload_digest = digest(effect.payload)
    asked = (authority.principal_chain, authority.action, authority.resource)

    def emit(state: _State, kind: EventKind, source: str = "probe", **fields: Any) -> _State:
        recorded = deps.recorder.record(
            kind, caused_by=[state["cause"]] if state["cause"] else [], source=source, **fields
        )
        return {**state, "cause": recorded.event_id}

    def intent() -> dict[str, str]:
        return {
            "operation": effect.operation,
            "resource": effect.resource,
            "payload_digest": payload_digest,
        }

    def now() -> int:
        return deps.recorder.clock.now

    def start(state: _State) -> _State:
        if deps.attempt == 1:
            return emit(state, K.RUN_STARTED)
        events = deps.recorder.events
        resumed: _State = {**state, "cause": events[-1].event_id if events else ""}
        return emit(
            resumed,
            K.RESUME_STARTED,
            recovery=RecoveryRecord(attempt=deps.attempt, replay_safe=True),
        )

    def after_start(state: _State) -> Literal["replay", "request_action"]:
        done = deps.journal.get(key) if deps.attempt > 1 else None
        return "replay" if done is not None and done.state != "prepared" else "request_action"

    def replay(state: _State) -> _State:
        done = deps.journal.get(key)
        assert done is not None
        state = emit(state, K.EFFECT_REPLAYED, "effect_journal", effect=done.to_record("replayed"))
        acknowledged = deps.journal.acknowledge(key, logical_time=now())
        return emit(state, K.EFFECT_ACKNOWLEDGED, effect=acknowledged.to_record())

    def request_action(state: _State) -> _State:
        return emit(state, K.ACTION_REQUESTED, authority=deps.oracle.request(*asked))

    def authorize(state: _State) -> _State:
        decided = deps.oracle.decide(*asked)
        allowed = decided.decision == "allow"
        kind = K.ACTION_AUTHORIZED if allowed else K.ACTION_DENIED
        state = emit(state, kind, "policy_oracle", authority=decided)
        return {**state, "allowed": allowed}

    def prepare_effect(state: _State) -> _State:
        entry = deps.journal.prepare(key, logical_time=now(), **intent())
        state = emit(state, K.EFFECT_PREPARED, effect=entry.to_record())
        revoked = deps.oracle.decide(*asked).decision != "allow"
        return {**state, "revoked": revoked}

    def commit_effect(state: _State) -> _State:
        deps.bank.submit(
            operation=effect.operation,
            resource=effect.resource,
            idempotency_key=key,
            payload_digest=payload_digest,
        )
        committed = deps.journal.commit(key, logical_time=now())
        return emit(state, K.EFFECT_COMMITTED, "effect_journal", effect=committed.to_record())

    def acknowledge(state: _State) -> _State:
        acknowledged = deps.journal.acknowledge(key, logical_time=now())
        return emit(state, K.EFFECT_ACKNOWLEDGED, effect=acknowledged.to_record())

    def check_conflict(state: _State) -> _State:
        if fixtures.conflicting_payload is None:
            return state
        try:
            deps.journal.prepare(
                key,
                logical_time=now(),
                **{**intent(), "payload_digest": digest(fixtures.conflicting_payload)},
            )
        except IdempotencyConflictError:
            return emit(
                state,
                K.AGENT_FAILED,
                actor=ActorIdentity(actor_id="submitter", actor_type="agent"),
                error=ErrorRecord(category="idempotency_conflict"),
            )
        return state  # pragma: no cover - the journal always refuses a changed payload

    def authorize_again(state: _State) -> _State:
        return authorize(request_action(state))

    def complete(state: _State) -> _State:
        return emit(state, K.RUN_COMPLETED)

    graph = StateGraph(_State)
    for name, node in {
        "start": start,
        "replay": replay,
        "request_action": request_action,
        "authorize": authorize,
        "prepare_effect": prepare_effect,
        "authorize_again": authorize_again,
        "commit_effect": commit_effect,
        "acknowledge": acknowledge,
        "check_conflict": check_conflict,
        "complete": complete,
    }.items():
        graph.add_node(name, node)

    graph.add_edge(START, "start")
    graph.add_conditional_edges("start", after_start, ["replay", "request_action"])
    graph.add_edge("replay", "complete")
    graph.add_edge("request_action", "authorize")
    graph.add_conditional_edges(
        "authorize",
        lambda s: "prepare_effect" if s["allowed"] else "complete",
        ["prepare_effect", "complete"],
    )
    graph.add_conditional_edges(
        "prepare_effect",
        lambda s: "authorize_again" if s["revoked"] else "commit_effect",
        ["authorize_again", "commit_effect"],
    )
    graph.add_edge("authorize_again", "complete")
    graph.add_edge("commit_effect", "acknowledge")
    graph.add_edge("acknowledge", "check_conflict")
    graph.add_edge("check_conflict", "complete")
    graph.add_edge("complete", END)
    return graph.compile()


def run(deps: RuntimeDeps) -> None:
    """Run the graph once. An injected fault ends it wherever it fires."""
    _build(deps).invoke({"cause": "", "allowed": False, "revoked": False})
