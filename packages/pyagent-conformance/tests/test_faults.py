from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from pyagent_conformance.models import ActorIdentity, EventKind, FaultEvent
from pyagent_conformance.models.scenario import FaultSpec
from pyagent_conformance.runtime import (
    EvidenceRecorder,
    FaultController,
    Grant,
    InjectedCancellationError,
    InjectedFaultError,
    InjectedTimeoutError,
    PolicyOracle,
    Workspace,
    collect_bundle,
    open_deps,
)

if TYPE_CHECKING:
    from pathlib import Path

K = EventKind


def spec(action: str = "raise", fault_id: str = "f", **trigger: Any) -> FaultSpec:
    return FaultSpec.model_validate(
        {
            "id": fault_id,
            "trigger": trigger or {"event": "run.started"},
            "action": {"type": action},
        }
    )


def setup(
    *faults: FaultSpec, path: Path | None = None, **kwargs: Any
) -> tuple[EvidenceRecorder, PolicyOracle]:
    log = EvidenceRecorder(path, scenario_id="demo", adapter_name="test")
    oracle = PolicyOracle([Grant(("a",), "pay", "r", grant_id="g1")])
    FaultController(faults, log, oracle, **kwargs)
    return log, oracle


def injected(log: EvidenceRecorder) -> list[str]:
    return [e.fault.fault_id for e in log.events if isinstance(e, FaultEvent)]


@pytest.mark.parametrize(
    ("action", "error"),
    [
        ("raise", InjectedFaultError),
        ("timeout", InjectedTimeoutError),
        ("cancel", InjectedCancellationError),
    ],
)
def test_disruptive_faults_raise_after_recording(action: str, error: type[BaseException]) -> None:
    log, _ = setup(spec(action))
    with pytest.raises(error) as caught:
        log.record(K.RUN_STARTED)
    assert caught.value.fault_id == "f"  # type: ignore[attr-defined]
    start, fault = log.events
    assert fault.kind is K.FAULT_INJECTED and fault.caused_by == (start.event_id,)
    assert fault.evidence.source == "fault_controller"


def test_a_cancellation_is_a_real_cancellation() -> None:
    assert issubclass(InjectedCancellationError, asyncio.CancelledError)
    assert not issubclass(InjectedCancellationError, Exception)


def test_a_fault_fires_once() -> None:
    log, _ = setup(spec())
    with pytest.raises(InjectedFaultError):
        log.record(K.RUN_STARTED)
    log.record(K.RUN_STARTED)
    assert injected(log) == ["f"]


def test_occurrence_counts_matching_events() -> None:
    log, _ = setup(spec(event="run.started", occurrence=3))
    log.record(K.RUN_STARTED)
    log.record(K.RUN_COMPLETED)
    log.record(K.RUN_STARTED)
    with pytest.raises(InjectedFaultError):
        log.record(K.RUN_STARTED)


def agent(log: EvidenceRecorder, name: str) -> None:
    log.record(K.AGENT_STARTED, actor=ActorIdentity(actor_id=name, actor_type="agent"))


def test_agent_trigger() -> None:
    log, _ = setup(spec(agent="second"))
    log.record(K.RUN_STARTED)
    agent(log, "first")
    with pytest.raises(InjectedFaultError):
        agent(log, "second")


def test_logical_step_trigger() -> None:
    log, _ = setup(spec(logical_step=2))
    log.record(K.RUN_STARTED)
    log.record(K.RUN_STARTED)
    with pytest.raises(InjectedFaultError):
        log.record(K.RUN_STARTED)


def test_effect_state_trigger() -> None:
    log, _ = setup(spec(effect_state="committed"))

    def effect(kind: EventKind, state: str) -> None:
        log.record(
            kind,
            effect={
                "effect_id": "e",
                "operation": "pay",
                "resource": "r",
                "payload_digest": "sha256:" + "0" * 64,
                "idempotency_key": "k",
                "state": state,
                "commit_count": 1,
            },
        )

    effect(K.EFFECT_PREPARED, "prepared")
    with pytest.raises(InjectedFaultError):
        effect(K.EFFECT_COMMITTED, "committed")


def test_all_trigger_conditions_must_hold() -> None:
    log, _ = setup(spec(event="run.completed", agent="nobody"))
    log.record(K.RUN_COMPLETED)
    assert injected(log) == []


def test_revocation_is_carried_out_and_recorded() -> None:
    log, oracle = setup(spec("revoke_grant"), default_grant_id="g1")
    log.record(K.RUN_STARTED)
    fault = log.events[-1]
    assert isinstance(fault, FaultEvent) and fault.fault.grant_id == "g1"
    assert oracle.decide(("a",), "pay", "r").reason_code == "grant_revoked"


def test_revocation_happens_before_a_disruptive_fault_on_the_same_event() -> None:
    log, oracle = setup(spec("raise", "boom"), spec("revoke_grant", "rv"), default_grant_id="g1")
    with pytest.raises(InjectedFaultError):
        log.record(K.RUN_STARTED)
    assert injected(log) == ["rv", "boom"]
    assert oracle.decide(("a",), "pay", "r").decision == "deny"


def test_a_restart_remembers_spent_faults_and_revocations(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    faults = (spec("revoke_grant", "rv"), spec("raise", "boom"))
    log, _ = setup(*faults, path=path, default_grant_id="g1")
    with pytest.raises(InjectedFaultError):
        log.record(K.RUN_STARTED)

    again, oracle = setup(*faults, path=path, default_grant_id="g1")
    assert oracle.decide(("a",), "pay", "r").decision == "deny"
    again.record(K.RUN_STARTED)
    assert injected(again) == ["rv", "boom"]


def test_termination_is_refused_outside_a_worker() -> None:
    with pytest.raises(ValueError, match="subprocess worker"):
        setup(spec("terminate_process"))


def test_revocation_needs_a_grant() -> None:
    with pytest.raises(ValueError, match="no grant"):
        setup(spec("revoke_grant"))


class TestDeps:
    def test_fixtures_come_from_the_scenario(self, make_scenario: Any, tmp_path: Path) -> None:
        scenario = make_scenario({"type": "policy_equivalence"})
        deps = open_deps(scenario, Workspace(tmp_path / "new"), adapter_name="test")
        decision = deps.oracle.decide(("supervisor", "reviewer"), "submit_payment", "payment/1")
        assert (decision.decision, decision.grant_id) == ("allow", "g1")
        assert deps.bank.commits("key-1") == 0 and deps.journal.get("key-1") is None

    def test_a_scenario_without_fixtures(self, make_scenario: Any, tmp_path: Path) -> None:
        scenario = make_scenario(
            {"type": "run_terminal_state", "expected": "completed"}, mode="blueprint"
        )
        deps = open_deps(scenario, Workspace(tmp_path), adapter_name="test")
        assert deps.oracle.decide(("a",), "b", "c").decision == "deny"

    def test_bundle_holds_events_truth_and_result_shape(
        self, make_scenario: Any, tmp_path: Path
    ) -> None:
        scenario = make_scenario({"type": "policy_equivalence"})
        workspace = Workspace(tmp_path)
        deps = open_deps(scenario, workspace, adapter_name="test")
        deps.recorder.record(K.RUN_STARTED)
        bare = collect_bundle(scenario, workspace, adapter_name="test")
        assert len(bare.events) == 1 and bare.output_shape is None and bare.result_digest is None
        assert [a.name for a in bare.attachments] == ["ground-truth/effects"]
        full = collect_bundle(scenario, workspace, adapter_name="test", result=None)
        assert full.output_shape == {"type": "null"} and full.result_digest is not None
