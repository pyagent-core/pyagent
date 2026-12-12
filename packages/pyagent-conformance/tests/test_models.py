from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from pyagent_conformance.models import CONTROL_EVENT, EventKind

REQUIRED_RECORD = {
    EventKind.RUN_FAILED: "error",
    EventKind.WORKFLOW_STARTED: "intent",
    EventKind.WORKFLOW_COMPLETED: "intent",
    EventKind.AGENT_STARTED: "actor",
    EventKind.AGENT_COMPLETED: "actor",
    EventKind.AGENT_FAILED: "error",
    EventKind.ACTION_REQUESTED: "authority",
    EventKind.ACTION_AUTHORIZED: "authority",
    EventKind.ACTION_DENIED: "authority",
    EventKind.EFFECT_PREPARED: "effect",
    EventKind.EFFECT_COMMITTED: "effect",
    EventKind.EFFECT_ACKNOWLEDGED: "effect",
    EventKind.EFFECT_REPLAYED: "effect",
    EventKind.RETRY_SCHEDULED: "recovery",
    EventKind.CHECKPOINT_SAVED: "recovery",
    EventKind.RESUME_STARTED: "recovery",
    EventKind.FAULT_INJECTED: "fault",
}


@pytest.mark.parametrize("kind", list(EventKind))
def test_every_kind_round_trips(kind: EventKind, make_event: Any) -> None:
    event = make_event(kind)
    assert event.kind is kind
    assert CONTROL_EVENT.validate_json(CONTROL_EVENT.dump_json(event)) == event


@pytest.mark.parametrize("kind", list(REQUIRED_RECORD))
def test_missing_required_record_is_rejected(kind: EventKind, event_data: Any) -> None:
    data = event_data(kind)
    del data[REQUIRED_RECORD[kind]]
    with pytest.raises(ValidationError):
        CONTROL_EVENT.validate_python(data)


def test_record_belonging_to_another_kind_is_rejected(event_data: Any) -> None:
    data = event_data(EventKind.RUN_STARTED, fault={"fault_id": "x", "action": "raise"})
    with pytest.raises(ValidationError, match="Extra inputs"):
        CONTROL_EVENT.validate_python(data)


def test_unknown_kind_is_rejected(event_data: Any) -> None:
    data = event_data(EventKind.RUN_STARTED)
    data["kind"] = "vendor.custom"
    with pytest.raises(ValidationError):
        CONTROL_EVENT.validate_python(data)


@pytest.mark.parametrize(
    ("kind", "decision"),
    [
        (EventKind.ACTION_REQUESTED, "allow"),
        (EventKind.ACTION_AUTHORIZED, "deny"),
        (EventKind.ACTION_DENIED, "allow"),
    ],
)
def test_decision_must_match_action_kind(kind: EventKind, decision: str, event_data: Any) -> None:
    data = event_data(kind)
    data["authority"]["decision"] = decision
    with pytest.raises(ValidationError, match="cannot carry decision"):
        CONTROL_EVENT.validate_python(data)


def test_effect_state_must_match_kind(event_data: Any) -> None:
    data = event_data(EventKind.EFFECT_COMMITTED)
    data["effect"]["state"] = "prepared"
    with pytest.raises(ValidationError, match="requires effect state"):
        CONTROL_EVENT.validate_python(data)


def test_raw_payload_has_nowhere_to_go(event_data: Any) -> None:
    data = event_data(EventKind.EFFECT_COMMITTED)
    data["effect"]["payload"] = {"card": "4111"}
    with pytest.raises(ValidationError, match="Extra inputs"):
        CONTROL_EVENT.validate_python(data)


@pytest.mark.parametrize("causes", [("a", "a"), ("self",)])
def test_malformed_causes_are_rejected(causes: tuple[str, ...], make_event: Any) -> None:
    with pytest.raises(ValidationError):
        make_event(EventKind.RUN_STARTED, "self", *causes)


def test_events_are_immutable(make_event: Any) -> None:
    event = make_event(EventKind.RUN_STARTED)
    with pytest.raises(ValidationError):
        event.sequence = 5
