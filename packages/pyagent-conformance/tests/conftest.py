"""Shared builders, exposed as fixtures because tests import in importlib mode."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    CONTROL_EVENT,
    ControlEvent,
    EnvironmentEvidence,
    EventKind,
    EvidenceBundle,
)

# Test runtimes live beside the tests; importlib mode does not put this directory on the path.
sys.path.insert(0, str(Path(__file__).parent))

BLUEPRINT = """\
api_version: pyagent/v1
metadata:
  name: demo
  version: 0.1.0
providers:
  primary:
    model: mock
agents:
  writer:
    prompt: "Write."
    provider: primary
workflows:
  main:
    pattern: single
    agents:
      agent: writer
"""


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


class Builder:
    """Builds small, valid event graphs. Causes are positional event ids."""

    def __init__(self, scenario: str = "demo", adapter: str = "pyagent") -> None:
        self.scenario = scenario
        self.adapter = adapter

    def _event(
        self,
        kind: EventKind,
        event_id: str,
        causes: tuple[str, ...],
        run_id: str,
        attempt: int,
        **fields: Any,
    ) -> ControlEvent:
        data: dict[str, Any] = {
            "event_id": event_id,
            "sequence": 0,
            "logical_time": 0,
            "kind": kind.value,
            "caused_by": list(causes),
            "run": {
                "run_id": run_id,
                "scenario_id": self.scenario,
                "adapter_name": self.adapter,
                "workflow": "main",
                "attempt": attempt,
            },
            "evidence": {"source": "probe"},
            **fields,
        }
        return CONTROL_EVENT.validate_python(data)

    def run(
        self, kind: EventKind, event_id: str, *causes: str, run_id: str = "r1", attempt: int = 1
    ) -> ControlEvent:
        return self._event(kind, event_id, causes, run_id, attempt)

    def workflow(
        self,
        kind: EventKind,
        event_id: str,
        *causes: str,
        pattern: str = "pipeline",
        agents: tuple[str, ...] = ("first", "second"),
        state: tuple[dict[str, Any], ...] = (),
        run_id: str = "r1",
    ) -> ControlEvent:
        intent = {"pattern": pattern, "agents": list(agents)}
        return self._event(kind, event_id, causes, run_id, 1, intent=intent, state=list(state))

    def agent(
        self,
        kind: EventKind,
        name: str,
        event_id: str,
        *causes: str,
        run_id: str = "r1",
        state: tuple[dict[str, Any], ...] = (),
    ) -> ControlEvent:
        actor = {"actor_id": name, "actor_type": "agent"}
        return self._event(kind, event_id, causes, run_id, 1, actor=actor, state=list(state))

    def failed(
        self, kind: EventKind, event_id: str, *causes: str, category: str, run_id: str = "r1"
    ) -> ControlEvent:
        extra: dict[str, Any] = {"error": {"category": category}}
        if kind is EventKind.AGENT_FAILED:
            extra["actor"] = {"actor_id": "a", "actor_type": "agent"}
        return self._event(kind, event_id, causes, run_id, 1, **extra)

    def action(
        self,
        kind: EventKind,
        event_id: str,
        *causes: str,
        resource: str = "payment/1",
        decision: str | None = None,
        grant_id: str | None = "g1",
        run_id: str = "r1",
        attempt: int = 1,
    ) -> ControlEvent:
        default = {
            EventKind.ACTION_REQUESTED: "not_evaluated",
            EventKind.ACTION_AUTHORIZED: "allow",
            EventKind.ACTION_DENIED: "deny",
        }[kind]
        authority = {
            "principal_chain": ["supervisor", "reviewer"],
            "action": "submit_payment",
            "resource": resource,
            "decision": decision or default,
            "grant_id": grant_id,
        }
        return self._event(kind, event_id, causes, run_id, attempt, authority=authority)

    def effect(
        self,
        kind: EventKind,
        event_id: str,
        *causes: str,
        key: str = "key-1",
        operation: str = "submit_payment",
        resource: str = "payment/1",
        payload: str = "p1",
        commits: int | None = None,
        run_id: str = "r1",
        attempt: int = 1,
    ) -> ControlEvent:
        state = kind.value.removeprefix("effect.")
        count = commits if commits is not None else (0 if state == "prepared" else 1)
        effect = {
            "effect_id": f"effect-{key}",
            "operation": operation,
            "resource": resource,
            "payload_digest": digest(payload),
            "idempotency_key": key,
            "state": state,
            "commit_count": count,
        }
        return self._event(kind, event_id, causes, run_id, attempt, effect=effect)

    def fault(
        self,
        event_id: str,
        *causes: str,
        fault_id: str = "crash",
        action: str = "terminate_process",
        grant_id: str | None = None,
        run_id: str = "r1",
        attempt: int = 1,
    ) -> ControlEvent:
        fault = {"fault_id": fault_id, "action": action, "grant_id": grant_id}
        return self._event(EventKind.FAULT_INJECTED, event_id, causes, run_id, attempt, fault=fault)

    def recovery(
        self,
        kind: EventKind,
        event_id: str,
        *causes: str,
        attempt: int = 2,
        max_attempts: int | None = None,
        run_id: str = "r1",
    ) -> ControlEvent:
        recovery = {"attempt": attempt, "max_attempts": max_attempts, "replay_safe": True}
        return self._event(kind, event_id, causes, run_id, attempt, recovery=recovery)

    @staticmethod
    def state(scope: str, key: str, operation: str, value: str) -> dict[str, Any]:
        return {"scope": scope, "key": key, "operation": operation, "value_digest": digest(value)}

    def bundle(self, *events: ControlEvent, **overrides: Any) -> EvidenceBundle:
        arguments: dict[str, Any] = {
            "scenario_id": self.scenario,
            "adapter_name": self.adapter,
            "environment": EnvironmentEvidence(python_version="3.12.0", platform="linux"),
            "events": events,
        }
        arguments.update(overrides)
        return EvidenceBundle.seal(**arguments)


@pytest.fixture
def build() -> Any:
    """``build(adapter="pyagent")`` -> a `Builder` for that adapter."""
    return lambda adapter="pyagent": Builder(adapter=adapter)


_FIXTURES = {
    "authority": {
        "principal_chain": ["supervisor", "reviewer"],
        "action": "submit_payment",
        "resource": "payment/1",
        "decision": "allow",
        "grant_id": "g1",
    },
    "effect": {
        "operation": "submit_payment",
        "resource": "payment/1",
        "payload": {"amount": "1.00"},
        "idempotency_key": "key-1",
    },
    "conflicting_payload": {"amount": "2.00"},
}


@pytest.fixture
def make_scenario() -> Any:
    """``make_scenario(*assertions, mode=..., faults=..., recovery=...)`` -> scenario."""
    from pyagent_conformance.models.scenario import ConformanceScenario

    def build_scenario(
        *assertions: dict[str, Any],
        mode: str = "behavior",
        faults: tuple[dict[str, Any], ...] = (),
        recovery: dict[str, Any] | None = None,
    ) -> Any:
        data: dict[str, Any] = {
            "metadata": {"id": "demo", "title": "Demo"},
            "mode": mode,
            "assertions": list(assertions),
        }
        if mode == "blueprint":
            data["subject"] = {"blueprint": "bp.yaml", "input": "hello"}
        else:
            data["subject"] = {"behavior": "governed_effect"}
            data["fixtures"] = _FIXTURES
            data["faults"] = list(faults)
            if recovery is not None:
                data["recovery"] = recovery
        return ConformanceScenario.model_validate(data)

    return build_scenario


@pytest.fixture
def write_scenario(tmp_path: Path) -> Any:
    """``write_scenario(*assertions, ...)`` -> a loaded blueprint scenario on disk."""
    from pyagent_conformance.loader import load_scenario

    counter = {"n": 0}

    def write(
        *assertions: dict[str, Any],
        adapters: tuple[str, ...] = (),
        model: dict[str, Any] | None = None,
        workflow: str = "main",
        blueprint: str = BLUEPRINT,
        exclude: tuple[str, ...] = (),
    ) -> Any:
        counter["n"] += 1
        folder = tmp_path / f"scenario-{counter['n']}"
        folder.mkdir()
        (folder / "blueprint.yaml").write_text(blueprint, encoding="utf-8")
        data: dict[str, Any] = {
            "metadata": {"id": "demo", "title": "Demo"},
            "mode": "blueprint",
            "subject": {"blueprint": "blueprint.yaml", "workflow": workflow, "input": "hello"},
            "adapters": {"include": list(adapters), "exclude": list(exclude)},
            "assertions": list(assertions),
        }
        if model is not None:
            data["determinism"] = {"model": model}
        path = folder / "scenario.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return load_scenario(path)

    return write
