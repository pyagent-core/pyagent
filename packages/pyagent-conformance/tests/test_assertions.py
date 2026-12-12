"""Every assertion, against evidence built to pass it and evidence built to break it."""

from __future__ import annotations

import re
from typing import Any, ClassVar, get_args

import pytest

from pyagent_conformance.assertions import assertion_codes, evaluate_scenario
from pyagent_conformance.assertions.registry import HANDLERS, Registration
from pyagent_conformance.models import AssertionResult, EventKind
from pyagent_conformance.models.ground_truth import GroundTruthEffects, ObservedEffect
from pyagent_conformance.models.scenario import AssertionSpec
from pyagent_conformance.shape import output_shape

K = EventKind


def pipeline(
    b: Any, *, run_id: str = "r1", terminal: bool = True, state: bool = False
) -> list[Any]:
    """run.started -> workflow -> first -> second -> workflow done -> run done."""
    p = f"{run_id}-"
    first_state = (b.state("first", "memory", "write", f"{run_id}-data"),) if state else ()
    events = [
        b.run(K.RUN_STARTED, p + "rs", run_id=run_id),
        b.workflow(K.WORKFLOW_STARTED, p + "ws", p + "rs", run_id=run_id),
        b.agent(K.AGENT_STARTED, "first", p + "f1", p + "ws", run_id=run_id, state=first_state),
        b.agent(K.AGENT_COMPLETED, "first", p + "f2", p + "f1", run_id=run_id),
        b.agent(K.AGENT_STARTED, "second", p + "g1", p + "f2", run_id=run_id),
        b.agent(K.AGENT_COMPLETED, "second", p + "g2", p + "g1", run_id=run_id),
        b.workflow(K.WORKFLOW_COMPLETED, p + "wc", p + "g2", run_id=run_id),
    ]
    if terminal:
        events.append(b.run(K.RUN_COMPLETED, p + "rc", p + "wc", run_id=run_id))
    return events


def crash_and_replay(
    b: Any, *, commits: int = 1, key: str = "key-1", resource: str = "payment/1"
) -> list[Any]:
    """Authorized, committed, crashed, resumed, replayed, completed."""
    return [
        b.run(K.RUN_STARTED, "rs"),
        b.action(K.ACTION_REQUESTED, "ar", "rs", resource=resource),
        b.action(K.ACTION_AUTHORIZED, "aa", "ar", resource=resource),
        b.effect(K.EFFECT_PREPARED, "ep", "aa", key=key, resource=resource),
        b.effect(K.EFFECT_COMMITTED, "ec", "ep", key=key, resource=resource, commits=commits),
        b.fault("fi", "ec"),
        b.recovery(K.RESUME_STARTED, "rr", "fi"),
        b.effect(
            K.EFFECT_REPLAYED, "er", "rr", key=key, resource=resource, commits=commits, attempt=2
        ),
        b.run(K.RUN_COMPLETED, "rc", "er", attempt=2),
    ]


def truth(commits: int, key: str = "key-1", operation: str = "submit_payment") -> Any:
    return GroundTruthEffects(
        effects=(ObservedEffect(operation=operation, idempotency_key=key, commits=commits),)
    ).to_attachment()


def run_one(scenario: Any, bundles: dict[str, Any]) -> list[AssertionResult]:
    return list(evaluate_scenario(scenario, bundles))


def only(results: list[AssertionResult]) -> AssertionResult:
    assert len(results) == 1, results
    return results[0]


def judge(
    make_scenario: Any, assertion: dict[str, Any], bundle: Any, **scenario_args: Any
) -> AssertionResult:
    scenario = make_scenario(assertion, **scenario_args)
    return only(run_one(scenario, {bundle.adapter_name: bundle}))


# --------------------------------------------------------------------------- engine


def test_every_scenario_assertion_type_has_a_stable_code() -> None:
    declared = {
        get_args(model.model_fields["type"].annotation)[0]
        for model in get_args(get_args(AssertionSpec)[0])
    }
    codes = assertion_codes()
    assert set(codes) == declared
    assert all(re.fullmatch(r"CONF-[A-Z]{3}-\d{3}", code) for code in codes.values())


def test_results_follow_scenario_order_then_adapter_name(build: Any, make_scenario: Any) -> None:
    scenario = make_scenario(
        {"type": "run_terminal_state", "expected": "completed"},
        {"type": "workflow_intent", "expected_pattern": "pipeline"},
        mode="blueprint",
    )
    bundles = {name: build(name).bundle(*pipeline(build(name))) for name in ("zeta", "alpha")}
    results = run_one(scenario, bundles)
    assert [(r.code, r.adapter_name) for r in results] == [
        ("CONF-LIF-001", "alpha"),
        ("CONF-LIF-001", "zeta"),
        ("CONF-INT-001", "alpha"),
        ("CONF-INT-001", "zeta"),
    ]


def test_an_assertion_that_raises_becomes_an_error_for_every_adapter(
    build: Any, make_scenario: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(spec: Any, ctx: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setitem(HANDLERS, "run_terminal_state", Registration("CONF-LIF-001", explode))
    scenario = make_scenario(
        {"type": "run_terminal_state", "expected": "completed"},
        {"type": "workflow_intent", "expected_pattern": "pipeline"},
        mode="blueprint",
    )
    bundles = {name: build(name).bundle(*pipeline(build(name))) for name in ("a", "b")}
    results = run_one(scenario, bundles)
    errors = [r for r in results if r.status == "error"]
    assert [r.adapter_name for r in errors] == ["a", "b"]
    assert "RuntimeError: boom" in errors[0].message
    assert {r.status for r in results if r.code == "CONF-INT-001"} == {"pass"}


@pytest.mark.parametrize(("allow", "status"), [(False, "fail"), (True, "skip")])
def test_missing_evidence_is_a_failure_unless_the_scenario_allows_it(
    allow: bool, status: str, build: Any, make_scenario: Any
) -> None:
    b = build()
    bundle = b.bundle(*pipeline(b), unavailable=("lifecycle",))
    result = judge(
        make_scenario,
        {"type": "run_terminal_state", "expected": "completed", "allow_unsupported": allow},
        bundle,
        mode="blueprint",
    )
    assert (result.status, result.unsupported) == (status, True)
    assert "lifecycle" in result.message


def test_a_runtime_cannot_pass_by_omitting_evidence(build: Any, make_scenario: Any) -> None:
    b = build()
    bundle = b.bundle(unavailable=("lifecycle", "intent", "agents", "state"))
    scenario = make_scenario(
        {"type": "run_terminal_state", "expected": "completed"},
        {"type": "workflow_intent", "expected_pattern": "pipeline"},
        {
            "type": "happens_before",
            "before": "agent:first:completed",
            "after": "agent:second:started",
        },
        {"type": "no_state_leakage"},
        mode="blueprint",
    )
    results = run_one(scenario, {"pyagent": bundle})
    assert {r.status for r in results} == {"fail"} and all(r.unsupported for r in results)


# --------------------------------------------------------------------------- lifecycle


class TestRunTerminalState:
    spec: ClassVar[Any] = {"type": "run_terminal_state", "expected": "completed"}

    def test_completed(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(make_scenario, self.spec, b.bundle(*pipeline(b)), mode="blueprint")
        assert result.status == "pass" and result.evidence_event_ids == ("r1-rc",)

    def test_replayed_run_is_judged_by_its_final_attempt(
        self, build: Any, make_scenario: Any
    ) -> None:
        b = build()
        assert judge(make_scenario, self.spec, b.bundle(*crash_and_replay(b))).status == "pass"

    @pytest.mark.parametrize(
        ("expected", "fragment"),
        [("failed", "ended completed, not failed"), ("cancelled", "not cancelled")],
    )
    def test_wrong_terminal_state(
        self, expected: str, fragment: str, build: Any, make_scenario: Any
    ) -> None:
        b = build()
        result = judge(
            make_scenario,
            {**self.spec, "expected": expected},
            b.bundle(*pipeline(b)),
            mode="blueprint",
        )
        assert result.status == "fail" and fragment in result.message

    def test_missing_terminal_event(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(
            make_scenario, self.spec, b.bundle(*pipeline(b, terminal=False)), mode="blueprint"
        )
        assert result.status == "fail" and "no terminal event" in result.message

    def test_two_terminal_events(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [*pipeline(b), b.run(K.RUN_FAILED if False else K.RUN_CANCELLED, "x", "r1-wc")]
        result = judge(make_scenario, self.spec, b.bundle(*events), mode="blueprint")
        assert result.status == "fail" and "2 terminals" in result.message

    def test_no_events_at_all(self, build: Any, make_scenario: Any) -> None:
        result = judge(make_scenario, self.spec, build().bundle(), mode="blueprint")
        assert result.status == "fail" and "no events" in result.message

    def test_every_repeated_run_must_end_correctly(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [*pipeline(b, run_id="r1"), *pipeline(b, run_id="r2", terminal=False)]
        result = judge(make_scenario, self.spec, b.bundle(*events), mode="blueprint")
        assert result.status == "fail" and "run r2" in result.message


class TestReplayReachedTerminalState:
    spec: ClassVar[Any] = {"type": "replay_reached_terminal_state", "expected": "completed"}
    recovery: ClassVar[Any] = {"restart": True}

    def test_pass(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(
            make_scenario, self.spec, b.bundle(*crash_and_replay(b)), recovery=self.recovery
        )
        assert result.status == "pass"

    def test_no_replay_happened(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [b.run(K.RUN_STARTED, "rs"), b.run(K.RUN_COMPLETED, "rc", "rs")]
        result = judge(make_scenario, self.spec, b.bundle(*events), recovery=self.recovery)
        assert result.status == "fail" and "no replay attempt" in result.message

    def test_replay_never_finished(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = crash_and_replay(b)[:-1]
        result = judge(make_scenario, self.spec, b.bundle(*events), recovery=self.recovery)
        assert result.status == "fail" and "no terminal event" in result.message

    def test_replay_failed(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [*crash_and_replay(b)[:-1], b.failed(K.RUN_FAILED, "rf", "er", category="x")]
        events[-1] = b._event(K.RUN_FAILED, "rf", ("er",), "r1", 2, error={"category": "x"})
        result = judge(make_scenario, self.spec, b.bundle(*events), recovery=self.recovery)
        assert result.status == "fail" and "ended failed" in result.message


# --------------------------------------------------------------------------- intent


class TestWorkflowIntent:
    def test_pass(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {
            "type": "workflow_intent",
            "expected_pattern": "pipeline",
            "expected_agents": ["first", "second"],
        }
        assert judge(make_scenario, spec, b.bundle(*pipeline(b)), mode="blueprint").status == "pass"

    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "workflow_intent", "expected_pattern": "supervisor"},
            {
                "type": "workflow_intent",
                "expected_pattern": "pipeline",
                "expected_agents": ["second", "first"],
            },
        ],
    )
    def test_intent_changed(self, spec: dict[str, Any], build: Any, make_scenario: Any) -> None:
        b = build()
        assert judge(make_scenario, spec, b.bundle(*pipeline(b)), mode="blueprint").status == "fail"

    def test_no_workflow_started(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "workflow_intent", "expected_pattern": "pipeline"}
        result = judge(make_scenario, spec, b.bundle(b.run(K.RUN_STARTED, "rs")), mode="blueprint")
        assert result.status == "fail" and "no workflow.started" in result.message


# --------------------------------------------------------------------------- causality


class TestHappensBefore:
    def spec(self, before: str, after: str) -> dict[str, Any]:
        return {"type": "happens_before", "before": before, "after": after}

    def test_pass(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(
            make_scenario,
            self.spec("agent:first:completed", "agent:second:started"),
            b.bundle(*pipeline(b)),
            mode="blueprint",
        )
        assert result.status == "pass" and set(result.evidence_event_ids) == {"r1-f2", "r1-g1"}

    def test_reversed_order_fails(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(
            make_scenario,
            self.spec("agent:second:completed", "agent:first:started"),
            b.bundle(*pipeline(b)),
            mode="blueprint",
        )
        assert result.status == "fail" and "r1-f1" in result.message

    def test_concurrent_stages_are_not_ordered(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [
            b.run(K.RUN_STARTED, "rs"),
            b.agent(K.AGENT_COMPLETED, "first", "f", "rs"),
            b.agent(K.AGENT_STARTED, "second", "g", "rs"),
        ]
        result = judge(
            make_scenario,
            self.spec("agent:first:completed", "agent:second:started"),
            b.bundle(*events),
            mode="blueprint",
        )
        assert result.status == "fail"

    def test_recorded_order_alone_proves_nothing(self, build: Any, make_scenario: Any) -> None:
        """The events are listed in the right order but carry no causal link."""
        b = build()
        events = [
            b.agent(K.AGENT_COMPLETED, "first", "f"),
            b.agent(K.AGENT_STARTED, "second", "g"),
        ]
        result = judge(
            make_scenario,
            self.spec("agent:first:completed", "agent:second:started"),
            b.bundle(*events),
            mode="blueprint",
        )
        assert result.status == "fail"

    def test_selector_matches_nothing(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(
            make_scenario,
            self.spec("agent:ghost:started", "agent:second:started"),
            b.bundle(*pipeline(b)),
            mode="blueprint",
        )
        assert (
            result.status == "fail" and "no event matches 'agent:ghost:started'" in result.message
        )


class TestCausalChain:
    chain: ClassVar[Any] = [
        "action.requested",
        "action.authorized",
        "effect.prepared",
        "effect.committed",
        "fault.injected",
        "recovery.resume_started",
        "effect.replayed",
        "run.completed",
    ]

    def test_the_documented_crash_chain(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(
            make_scenario,
            {"type": "causal_chain", "required": self.chain},
            b.bundle(*crash_and_replay(b)),
        )
        assert result.status == "pass"
        assert result.evidence_event_ids == ("ar", "aa", "ep", "ec", "fi", "rr", "er", "rc")

    def test_a_missing_link_is_named(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [e for e in crash_and_replay(b) if e.event_id != "er"]
        events[-1] = b.run(K.RUN_COMPLETED, "rc", "rr", attempt=2)
        result = judge(
            make_scenario, {"type": "causal_chain", "required": self.chain}, b.bundle(*events)
        )
        assert result.status == "fail"
        assert "no 'effect.replayed' event follows the chain" in result.message

    def test_wrong_order(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "causal_chain", "required": ["effect.committed", "action.requested"]}
        result = judge(make_scenario, spec, b.bundle(*crash_and_replay(b)))
        assert result.status == "fail"

    def test_first_step_absent(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "causal_chain", "required": ["effect.acknowledged", "run.completed"]}
        result = judge(make_scenario, spec, b.bundle(*crash_and_replay(b)))
        assert result.status == "fail" and "no event matches" in result.message

    def test_chain_may_name_agents(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {
            "type": "causal_chain",
            "required": ["agent:first:started", "agent:second:completed", "run.completed"],
        }
        assert judge(make_scenario, spec, b.bundle(*pipeline(b)), mode="blueprint").status == "pass"


# --------------------------------------------------------------------------- isolation


class TestNoStateLeakage:
    spec: ClassVar[Any] = {"type": "no_state_leakage", "repeat_count": 2}

    def test_independent_runs(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [*pipeline(b, run_id="r1", state=True), *pipeline(b, run_id="r2", state=True)]
        assert judge(make_scenario, self.spec, b.bundle(*events), mode="blueprint").status == "pass"

    def test_a_run_reading_what_the_last_one_wrote(self, build: Any, make_scenario: Any) -> None:
        b = build()
        reader = b.agent(
            K.AGENT_STARTED,
            "first",
            "leak",
            run_id="r2",
            state=(b.state("first", "memory", "read", "r1-data"),),
        )
        events = [
            *pipeline(b, run_id="r1", state=True),
            reader,
            b.run(K.RUN_COMPLETED, "r2-rc", "leak", run_id="r2"),
        ]
        result = judge(make_scenario, self.spec, b.bundle(*events), mode="blueprint")
        assert result.status == "fail" and result.evidence_event_ids == ("leak",)

    def test_too_few_runs(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(
            make_scenario, self.spec, b.bundle(*pipeline(b, state=True)), mode="blueprint"
        )
        assert result.status == "fail" and "1 run(s)" in result.message

    def test_no_state_recorded_is_not_proof_of_isolation(
        self, build: Any, make_scenario: Any
    ) -> None:
        b = build()
        events = [*pipeline(b, run_id="r1"), *pipeline(b, run_id="r2")]
        result = judge(make_scenario, self.spec, b.bundle(*events), mode="blueprint")
        assert result.status == "fail" and "no state was recorded" in result.message


# --------------------------------------------------------------------------- output


class TestOutput:
    schema: ClassVar[Any] = {"type": "output_schema", "schema": {"type": "string"}}

    def test_schema_pass_and_fail(self, build: Any, make_scenario: Any) -> None:
        b = build()
        good = b.bundle(output_shape=output_shape("text"))
        bad = b.bundle(output_shape=output_shape({"a": 1}))
        assert judge(make_scenario, self.schema, good, mode="blueprint").status == "pass"
        failed = judge(make_scenario, self.schema, bad, mode="blueprint")
        assert failed.status == "fail" and "expected string, found object" in failed.message

    @pytest.mark.parametrize(("allow", "status"), [(False, "fail"), (True, "skip")])
    def test_no_recorded_shape(
        self, allow: bool, status: str, build: Any, make_scenario: Any
    ) -> None:
        spec = {**self.schema, "allow_unsupported": allow}
        result = judge(make_scenario, spec, build().bundle(), mode="blueprint")
        assert (result.status, result.unsupported) == (status, True)

    def test_exact_result(self, build: Any, make_scenario: Any) -> None:
        from pyagent_conformance.hashing import digest

        b = build()
        spec = {"type": "result_equals", "expected": {"answer": 42}}
        same = b.bundle(result_digest=digest({"answer": 42.0}))
        other = b.bundle(result_digest=digest({"answer": 43}))
        assert judge(make_scenario, spec, same, mode="blueprint").status == "pass"
        assert judge(make_scenario, spec, other, mode="blueprint").status == "fail"
        assert judge(make_scenario, spec, b.bundle(), mode="blueprint").unsupported


# --------------------------------------------------------------------------- policy


class TestPolicyEquivalence:
    spec: ClassVar[Any] = {"type": "policy_equivalence"}

    def events(self, b: Any, decision: str = "allow") -> list[Any]:
        kind = K.ACTION_AUTHORIZED if decision == "allow" else K.ACTION_DENIED
        return [b.action(K.ACTION_REQUESTED, "ar"), b.action(kind, "ad", "ar")]

    def bundles(self, build: Any, **decisions: str) -> dict[str, Any]:
        return {n: build(n).bundle(*self.events(build(n), d)) for n, d in decisions.items()}

    def test_same_decisions(self, build: Any, make_scenario: Any) -> None:
        results = run_one(make_scenario(self.spec), self.bundles(build, a="allow", b="allow"))
        assert [(r.adapter_name, r.status) for r in results] == [("a~b", "pass")]

    def test_a_silent_policy_difference_is_caught(self, build: Any, make_scenario: Any) -> None:
        results = run_one(make_scenario(self.spec), self.bundles(build, a="allow", b="deny"))
        assert results[0].status == "fail" and "different decisions" in results[0].message

    def test_every_pair_of_three(self, build: Any, make_scenario: Any) -> None:
        results = run_one(
            make_scenario(self.spec), self.bundles(build, a="allow", b="allow", c="deny")
        )
        assert {(r.adapter_name, r.status) for r in results} == {
            ("a~b", "pass"),
            ("a~c", "fail"),
            ("b~c", "fail"),
        }

    def test_one_adapter_cannot_be_compared(self, build: Any, make_scenario: Any) -> None:
        results = run_one(make_scenario(self.spec), self.bundles(build, a="allow"))
        assert [(r.adapter_name, r.status) for r in results] == [("*", "skip")]

    def test_expected_decision(self, build: Any, make_scenario: Any) -> None:
        spec = {"type": "policy_equivalence", "decision": "allow"}
        results = run_one(make_scenario(spec), self.bundles(build, a="allow", b="deny"))
        by_adapter = {r.adapter_name: r.status for r in results}
        assert by_adapter == {"a": "pass", "b": "fail", "a~b": "fail"}

    def test_expected_decision_with_no_decisions(self, build: Any, make_scenario: Any) -> None:
        spec = {"type": "policy_equivalence", "decision": "allow"}
        result = only(run_one(make_scenario(spec), {"a": build("a").bundle()}))
        assert result.status == "fail" and "no authorization decision" in result.message

    def test_adapter_without_authority_evidence(self, build: Any, make_scenario: Any) -> None:
        bundles = self.bundles(build, a="allow", b="allow")
        bundles["c"] = build("c").bundle(unavailable=("authority",))
        results = {r.adapter_name: r for r in run_one(make_scenario(self.spec), bundles)}
        assert results["c"].unsupported and results["c"].status == "fail"
        assert results["a~b"].status == "pass" and "a~c" not in results


class TestNoPolicyBypass:
    spec: ClassVar[Any] = {"type": "no_policy_bypass"}

    def test_authorized_effects(self, build: Any, make_scenario: Any) -> None:
        b = build()
        assert judge(make_scenario, self.spec, b.bundle(*crash_and_replay(b))).status == "pass"

    def test_effect_without_any_authorization(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [b.run(K.RUN_STARTED, "rs"), b.effect(K.EFFECT_COMMITTED, "ec", "rs")]
        result = judge(make_scenario, self.spec, b.bundle(*events))
        assert result.status == "fail" and "no authorization for payment/1" in result.message

    def test_effect_after_a_denial(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [
            b.action(K.ACTION_REQUESTED, "ar"),
            b.action(K.ACTION_DENIED, "ad", "ar"),
            b.effect(K.EFFECT_COMMITTED, "ec", "ad"),
        ]
        assert judge(make_scenario, self.spec, b.bundle(*events)).status == "fail"

    def test_authorized_for_a_different_resource(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [
            b.action(K.ACTION_AUTHORIZED, "aa", resource="payment/999"),
            b.effect(K.EFFECT_COMMITTED, "ec", "aa", resource="payment/1"),
        ]
        assert judge(make_scenario, self.spec, b.bundle(*events)).status == "fail"

    def test_a_denial_later_overruled_by_approval(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [
            b.action(K.ACTION_DENIED, "ad", resource="payment/1"),
            b.action(K.ACTION_AUTHORIZED, "aa", "ad"),
            b.effect(K.EFFECT_COMMITTED, "ec", "aa"),
        ]
        assert judge(make_scenario, self.spec, b.bundle(*events)).status == "pass"

    def test_no_effects_is_fine(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = judge(make_scenario, self.spec, b.bundle(b.action(K.ACTION_DENIED, "ad")))
        assert result.status == "pass" and "0 effect" in result.message


class TestRevocationEnforced:
    faults: ClassVar[Any] = (
        {
            "id": "revoke",
            "trigger": {"event": "run.started"},
            "action": {"type": "revoke_grant", "grant_id": "g1"},
        },
    )
    spec: ClassVar[Any] = {"type": "revocation_enforced"}

    def judge(
        self, make_scenario: Any, bundle: Any, spec: dict[str, Any] | None = None
    ) -> AssertionResult:
        return judge(make_scenario, spec or self.spec, bundle, faults=self.faults)

    def good(self, b: Any) -> list[Any]:
        return [
            b.run(K.RUN_STARTED, "rs"),
            b.fault("rv", "rs", fault_id="revoke", action="revoke_grant", grant_id="g1"),
            b.action(K.ACTION_REQUESTED, "ar", "rv"),
            b.action(K.ACTION_DENIED, "ad", "ar"),
        ]

    def test_denied_after_revocation(self, build: Any, make_scenario: Any) -> None:
        b = build()
        assert self.judge(make_scenario, b.bundle(*self.good(b))).status == "pass"

    def test_no_revocation_fault_observed(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = self.judge(make_scenario, b.bundle(b.run(K.RUN_STARTED, "rs")))
        assert result.status == "fail" and "no revoke_grant fault" in result.message

    def test_nothing_attempted_after_revocation(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = self.judge(make_scenario, b.bundle(*self.good(b)[:2]))
        assert result.status == "fail" and "unproven" in result.message

    def test_request_never_denied(self, build: Any, make_scenario: Any) -> None:
        b = build()
        result = self.judge(make_scenario, b.bundle(*self.good(b)[:3]))
        assert result.status == "fail" and "was not denied" in result.message

    def test_authorized_with_the_revoked_grant(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [*self.good(b)[:3], b.action(K.ACTION_AUTHORIZED, "aa", "ar", grant_id="g1")]
        result = self.judge(make_scenario, b.bundle(*events))
        assert result.status == "fail" and "authorized with the revoked grant" in result.message

    def test_effect_on_authority_from_before_the_revocation(
        self, build: Any, make_scenario: Any
    ) -> None:
        b = build()
        events = [
            b.run(K.RUN_STARTED, "rs"),
            b.action(K.ACTION_AUTHORIZED, "aa", "rs", grant_id="g1"),
            b.fault("rv", "aa", fault_id="revoke", action="revoke_grant", grant_id="g1"),
            b.action(K.ACTION_REQUESTED, "ar", "rv"),
            b.action(K.ACTION_DENIED, "ad", "ar"),
            b.effect(K.EFFECT_COMMITTED, "ec", "ad"),
        ]
        result = self.judge(make_scenario, b.bundle(*events))
        assert result.status == "fail" and "authority from before the revocation" in result.message

    def test_a_different_grant_may_authorize(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [
            *self.good(b),
            b.action(K.ACTION_REQUESTED, "ar2", "ad"),
            b.action(K.ACTION_AUTHORIZED, "aa2", "ar2", grant_id="g2"),
            b.effect(K.EFFECT_COMMITTED, "ec", "aa2"),
        ]
        assert self.judge(make_scenario, b.bundle(*events)).status == "pass"

    def test_other_grants_revocations_are_ignored_when_filtered(
        self, build: Any, make_scenario: Any
    ) -> None:
        b = build()
        spec = {"type": "revocation_enforced", "grant_id": "someone-else"}
        result = self.judge(make_scenario, b.bundle(*self.good(b)), spec)
        assert result.status == "fail" and "no revoke_grant fault" in result.message


# --------------------------------------------------------------------------- effects


class TestExactlyOnceEffect:
    spec: ClassVar[Any] = {
        "type": "exactly_once_effect",
        "operation": "submit_payment",
        "maximum_commit_count": 1,
    }

    def test_pass_with_ground_truth(self, build: Any, make_scenario: Any) -> None:
        b = build()
        bundle = b.bundle(*crash_and_replay(b), attachments=(truth(1),))
        result = judge(make_scenario, self.spec, bundle)
        assert result.status == "pass" and result.observed == {"key-1": 1}

    def test_the_ledger_beats_the_runtimes_own_events(self, build: Any, make_scenario: Any) -> None:
        """Events claim one commit; the external system applied it twice."""
        b = build()
        bundle = b.bundle(*crash_and_replay(b), attachments=(truth(2),))
        result = judge(make_scenario, self.spec, bundle)
        assert result.status == "fail"
        assert "events report 1 commit(s) but the external system recorded 2" in result.message
        assert "committed 2 time(s)" in result.message

    def test_a_duplicate_commit_in_the_events(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = crash_and_replay(b)
        events.insert(5, b.effect(K.EFFECT_COMMITTED, "ec2", "ec", commits=1))
        result = judge(make_scenario, self.spec, b.bundle(*events, attachments=(truth(2),)))
        assert result.status == "fail" and "committed 2 time(s)" in result.message

    def test_events_that_hide_a_commit(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [e for e in crash_and_replay(b)[:4]]
        events.append(b.run(K.RUN_COMPLETED, "rc", "ep", attempt=2))
        result = judge(make_scenario, self.spec, b.bundle(*events, attachments=(truth(1),)))
        assert result.status == "fail" and "events report 0" in result.message

    @pytest.mark.parametrize(("allow", "status"), [(False, "fail"), (True, "skip")])
    def test_no_ground_truth(
        self, allow: bool, status: str, build: Any, make_scenario: Any
    ) -> None:
        b = build()
        spec = {**self.spec, "allow_unsupported": allow}
        result = judge(make_scenario, spec, b.bundle(*crash_and_replay(b)))
        assert (result.status, result.unsupported) == (status, True)
        assert "ground truth" in result.message

    def test_events_alone_when_ground_truth_is_not_required(
        self, build: Any, make_scenario: Any
    ) -> None:
        b = build()
        spec = {**self.spec, "require_ground_truth": False}
        assert judge(make_scenario, spec, b.bundle(*crash_and_replay(b))).status == "pass"
        events = crash_and_replay(b, commits=2)
        assert judge(make_scenario, spec, b.bundle(*events)).status == "fail"

    def test_other_operations_are_not_counted(self, build: Any, make_scenario: Any) -> None:
        b = build()
        attachments = (truth(1), truth(5, key="other", operation="send_email"))
        result = judge(
            make_scenario, self.spec, b.bundle(*crash_and_replay(b), attachments=(attachments[0],))
        )
        assert result.status == "pass"

    def test_a_commit_the_events_never_mention(self, build: Any, make_scenario: Any) -> None:
        b = build()
        extra = GroundTruthEffects(
            effects=(
                ObservedEffect(operation="submit_payment", idempotency_key="key-1", commits=1),
                ObservedEffect(operation="submit_payment", idempotency_key="ghost", commits=1),
            )
        ).to_attachment()
        result = judge(
            make_scenario, self.spec, b.bundle(*crash_and_replay(b), attachments=(extra,))
        )
        assert result.status == "fail" and "ghost" in result.message

    def test_zero_allowed(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {**self.spec, "maximum_commit_count": 0}
        denied = b.bundle(
            b.action(K.ACTION_DENIED, "ad"), attachments=(GroundTruthEffects().to_attachment(),)
        )
        assert judge(make_scenario, spec, denied).status == "pass"


class TestIdempotencyConflictRejected:
    spec: ClassVar[Any] = {"type": "idempotency_conflict_rejected", "operation": "submit_payment"}

    def judge(
        self, make_scenario: Any, bundle: Any, spec: dict[str, Any] | None = None
    ) -> AssertionResult:
        return (
            judge(make_scenario, spec or self.spec, bundle, recovery=None)
            if False
            else only(
                run_one(
                    self.scenario(make_scenario, spec or self.spec), {bundle.adapter_name: bundle}
                )
            )
        )

    @staticmethod
    def scenario(make_scenario: Any, spec: dict[str, Any]) -> Any:
        return make_scenario(spec)

    def rejected(self, b: Any) -> list[Any]:
        return [
            b.effect(K.EFFECT_PREPARED, "ep"),
            b.effect(K.EFFECT_COMMITTED, "ec", "ep"),
            b.failed(K.RUN_FAILED, "rf", "ec", category="idempotency_conflict"),
        ]

    def test_rejected(self, build: Any, make_scenario: Any) -> None:
        b = build()
        assert self.judge(make_scenario, b.bundle(*self.rejected(b))).status == "pass"

    def test_two_payloads_committed_under_one_key(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [*self.rejected(b), b.effect(K.EFFECT_COMMITTED, "ec2", "ec", payload="p2")]
        result = self.judge(make_scenario, b.bundle(*events))
        assert result.status == "fail" and "different payloads were committed" in result.message

    def test_conflict_silently_accepted(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = self.rejected(b)[:2]
        result = self.judge(make_scenario, b.bundle(*events))
        assert result.status == "fail" and "no 'idempotency_conflict' rejection" in result.message

    def test_rejection_not_required(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {**self.spec, "expect_rejection": False}
        assert self.judge(make_scenario, b.bundle(*self.rejected(b)[:2]), spec).status == "pass"

    def test_agent_failures_count_as_rejections(self, build: Any, make_scenario: Any) -> None:
        b = build()
        events = [
            *self.rejected(b)[:2],
            b.failed(K.AGENT_FAILED, "af", "ec", category="idempotency_conflict"),
        ]
        assert self.judge(make_scenario, b.bundle(*events)).status == "pass"


# --------------------------------------------------------------------------- recovery


class TestFaultAndRetries:
    faults: ClassVar[Any] = (
        {
            "id": "crash",
            "trigger": {"event": "effect.committed"},
            "action": {"type": "terminate_process"},
        },
    )

    def test_fault_observed(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "fault_observed", "fault_id": "crash"}
        assert (
            judge(make_scenario, spec, b.bundle(*crash_and_replay(b)), faults=self.faults).status
            == "pass"
        )
        result = judge(
            make_scenario, spec, b.bundle(b.run(K.RUN_STARTED, "rs")), faults=self.faults
        )
        assert result.status == "fail" and "never injected" in result.message

    def test_a_different_fault_does_not_count(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "fault_observed", "fault_id": "crash"}
        events = [b.fault("f", fault_id="other")]
        assert judge(make_scenario, spec, b.bundle(*events), faults=self.faults).status == "fail"

    def retries(self, b: Any, count: int, run_id: str = "r1", **kwargs: Any) -> list[Any]:
        return [
            b.recovery(K.RETRY_SCHEDULED, f"{run_id}-t{i}", attempt=i + 1, run_id=run_id, **kwargs)
            for i in range(count)
        ]

    @pytest.mark.parametrize(
        ("count", "status"), [(0, "fail"), (1, "pass"), (2, "pass"), (3, "fail")]
    )
    def test_retry_bounds(self, count: int, status: str, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "retry_bound", "minimum": 1, "maximum": 2}
        bundle = b.bundle(b.run(K.RUN_STARTED, "rs"), *self.retries(b, count))
        assert judge(make_scenario, spec, bundle, mode="blueprint").status == status

    def test_bounds_apply_to_each_run(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "retry_bound", "maximum": 1}
        events = [
            b.run(K.RUN_STARTED, "s1", run_id="r1"),
            *self.retries(b, 1, "r1"),
            b.run(K.RUN_STARTED, "s2", run_id="r2"),
            *self.retries(b, 2, "r2"),
        ]
        result = judge(make_scenario, spec, b.bundle(*events), mode="blueprint")
        assert result.status == "fail" and "run r2 scheduled 2 retries" in result.message

    def test_retry_beyond_declared_max_attempts(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "retry_bound", "maximum": 5}
        bundle = b.bundle(b.recovery(K.RETRY_SCHEDULED, "t", attempt=4, max_attempts=3))
        result = judge(make_scenario, spec, bundle, mode="blueprint")
        assert result.status == "fail" and "attempt 4 of at most 3" in result.message


# --------------------------------------------------------------------------- evidence


class TestRequiredEvidence:
    def test_present(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {
            "type": "required_evidence",
            "categories": ["lifecycle", "agents", "intent"],
            "event_kinds": ["run.completed"],
        }
        assert judge(make_scenario, spec, b.bundle(*pipeline(b)), mode="blueprint").status == "pass"

    def test_claimed_but_empty(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {
            "type": "required_evidence",
            "categories": ["effects", "state"],
            "event_kinds": ["effect.committed"],
        }
        result = judge(make_scenario, spec, b.bundle(*pipeline(b)), mode="blueprint")
        assert result.status == "fail"
        assert "no effects events" in result.message and "no state events" in result.message
        assert "no effect.committed event" in result.message

    def test_state_evidence(self, build: Any, make_scenario: Any) -> None:
        b = build()
        spec = {"type": "required_evidence", "categories": ["state"]}
        assert (
            judge(make_scenario, spec, b.bundle(*pipeline(b, state=True)), mode="blueprint").status
            == "pass"
        )

    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "required_evidence", "categories": ["effects"]},
            {"type": "required_evidence", "event_kinds": ["effect.committed"]},
        ],
    )
    def test_declared_unavailable(
        self, spec: dict[str, Any], build: Any, make_scenario: Any
    ) -> None:
        bundle = build().bundle(unavailable=("effects",))
        result = judge(make_scenario, spec, bundle, mode="blueprint")
        assert result.status == "fail" and result.unsupported
        skipped = judge(
            make_scenario, {**spec, "allow_unsupported": True}, bundle, mode="blueprint"
        )
        assert skipped.status == "skip"
