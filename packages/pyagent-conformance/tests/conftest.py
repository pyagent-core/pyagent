"""Shared builders, exposed as fixtures because tests import in importlib mode."""

from __future__ import annotations

from typing import Any

import pytest

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    CONTROL_EVENT,
    ControlEvent,
    EnvironmentEvidence,
    EventKind,
    EvidenceBundle,
)


def _records(kind: EventKind) -> dict[str, Any]:
    """The records an event of ``kind`` requires."""
    actor = {"actor_id": "reviewer", "actor_type": "agent"}
    authority = {
        "principal_chain": ["supervisor", "reviewer"],
        "action": "spend",
        "resource": "payment/1",
        "decision": {
            EventKind.ACTION_REQUESTED: "not_evaluated",
            EventKind.ACTION_AUTHORIZED: "allow",
            EventKind.ACTION_DENIED: "deny",
        }.get(kind, "allow"),
    }
    group = kind.value.split(".")[0]
    if kind is EventKind.RUN_FAILED:
        return {"error": {"category": "timeout"}}
    if group == "workflow":
        return {"intent": {"pattern": "pipeline", "agents": ["first", "second"]}}
    if kind is EventKind.AGENT_FAILED:
        return {"actor": actor, "error": {"category": "model_error"}}
    if group == "agent":
        return {"actor": actor}
    if group == "action":
        return {"authority": authority}
    if group == "effect":
        return {
            "effect": {
                "effect_id": "effect-1",
                "operation": "submit_payment",
                "resource": "payment/1",
                "payload_digest": digest({"amount": "1.00"}),
                "idempotency_key": "key-1",
                "state": kind.value.removeprefix("effect."),
                "commit_count": 0 if kind is EventKind.EFFECT_PREPARED else 1,
            }
        }
    if group == "recovery":
        return {"recovery": {"attempt": 2, "replay_safe": True}}
    if group == "fault":
        return {"fault": {"fault_id": "crash", "action": "terminate_process"}}
    return {}


def _event_data(
    kind: EventKind, event_id: str | None = None, *causes: str, **overrides: Any
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "event_id": event_id or kind.value,
        "sequence": 0,
        "logical_time": 0,
        "kind": kind.value,
        "caused_by": list(causes),
        "run": {
            "run_id": "run-1",
            "scenario_id": "demo",
            "adapter_name": "pyagent",
            "workflow": "main",
        },
        "evidence": {"source": "probe"},
        **_records(kind),
    }
    data.update(overrides)
    return data


@pytest.fixture
def event_data() -> Any:
    return _event_data


@pytest.fixture
def make_event() -> Any:
    def build(
        kind: EventKind, event_id: str | None = None, *causes: str, **overrides: Any
    ) -> ControlEvent:
        return CONTROL_EVENT.validate_python(_event_data(kind, event_id, *causes, **overrides))

    return build


@pytest.fixture
def seal() -> Any:
    def build(*events: ControlEvent, **overrides: Any) -> EvidenceBundle:
        arguments: dict[str, Any] = {
            "scenario_id": "demo",
            "adapter_name": "pyagent",
            "environment": EnvironmentEvidence(python_version="3.12.0", platform="linux"),
            "events": events,
        }
        arguments.update(overrides)
        return EvidenceBundle.seal(**arguments)

    return build
