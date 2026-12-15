"""Two runtimes are equivalent when they preserve behavior, however they record it."""

from __future__ import annotations

from typing import Any

import pytest

from pyagent_conformance.assertions import evaluate_scenario
from pyagent_conformance.comparison import (
    UNAVAILABLE,
    compare_all,
    compare_pair,
    facts,
    summarize_consensus,
)
from pyagent_conformance.models import DiagnosticEvidence, EventKind
from pyagent_conformance.models.ground_truth import GroundTruthEffects, ObservedEffect
from pyagent_conformance.shape import output_shape

K = EventKind


def payment(b: Any, *, decision: str = "allow", commits: int = 1, replay: bool = True) -> list[Any]:
    kind = K.ACTION_AUTHORIZED if decision == "allow" else K.ACTION_DENIED
    events = [
        b.run(K.RUN_STARTED, "rs"),
        b.action(K.ACTION_REQUESTED, "ar", "rs"),
        b.action(kind, "ad", "ar"),
        b.effect(K.EFFECT_PREPARED, "ep", "ad"),
        b.effect(K.EFFECT_COMMITTED, "ec", "ep", commits=commits),
    ]
    last = "ec"
    if replay:
        events += [
            b.fault("fi", "ec"),
            b.recovery(K.RESUME_STARTED, "rr", "fi"),
            b.effect(K.EFFECT_REPLAYED, "er", "rr", commits=commits, attempt=2),
        ]
        last = "er"
    events.append(b.run(K.RUN_COMPLETED, "rc", last, attempt=2 if replay else 1))
    return events


def truth(commits: int) -> Any:
    return GroundTruthEffects(
        effects=(
            ObservedEffect(operation="submit_payment", idempotency_key="key-1", commits=commits),
        )
    ).to_attachment()


def pair(
    build: Any,
    left: Any,
    right: Any,
    left_args: dict[str, Any] | None = None,
    right_args: dict[str, Any] | None = None,
) -> Any:
    a, b = build("alpha"), build("beta")
    return compare_pair(
        "alpha",
        a.bundle(*left(a), **(left_args or {})),
        "beta",
        b.bundle(*right(b), **(right_args or {})),
    )


def equivalent_pair(build: Any, left: Any = payment, right: Any = payment) -> Any:
    return pair(build, left, right)


def test_identical_behavior_is_equivalent(build: Any) -> None:
    result = equivalent_pair(build)
    assert result.equivalent and result.divergences == ()
    assert (result.left, result.right) == ("alpha", "beta")


def test_event_ids_and_recording_order_do_not_matter(build: Any) -> None:
    def renamed(b: Any) -> list[Any]:
        events = payment(b)
        mapping = {e.event_id: f"x-{e.event_id}" for e in events}
        return [
            e.model_copy(
                update={
                    "event_id": mapping[e.event_id],
                    "caused_by": tuple(mapping[c] for c in e.caused_by),
                }
            )
            for e in reversed(events)
        ]

    assert equivalent_pair(build, right=renamed).equivalent


def test_an_agent_that_only_started_is_not_a_finished_step(build: Any) -> None:
    def with_started_helper(b: Any) -> list[Any]:
        events = payment(b)
        return [events[0], b.agent(K.AGENT_STARTED, "helper", "noise", "rs"), *events[1:]]

    assert equivalent_pair(build, right=with_started_helper).equivalent


def test_an_extra_completed_agent_changes_the_workflow(build: Any) -> None:
    def with_helper(b: Any) -> list[Any]:
        events = payment(b)
        helper = [
            b.agent(K.AGENT_STARTED, "helper", "h1", "rs"),
            b.agent(K.AGENT_COMPLETED, "helper", "h2", "h1"),
        ]
        return [events[0], *helper, *events[1:]]

    result = equivalent_pair(build, right=with_helper)
    assert [d.category for d in result.divergences] == ["workflow_path"]
    assert "completed:helper" in result.divergences[0].message


@pytest.mark.parametrize(
    ("kwargs", "category", "fragment"),
    [
        ({"decision": "deny"}, "policy", "'allow'"),
        ({"commits": 2}, "effects", "max_commit_count"),
    ],
)
def test_behavioral_differences_are_named(
    kwargs: dict[str, Any], category: str, fragment: str, build: Any
) -> None:
    def changed(b: Any) -> list[Any]:
        return payment(b, **kwargs)

    result = equivalent_pair(build, right=changed)
    assert not result.equivalent
    assert category in {d.category for d in result.divergences}
    assert any(fragment in d.message for d in result.divergences)


def test_divergences_point_at_the_events_on_both_sides(build: Any) -> None:
    result = equivalent_pair(build, right=lambda b: payment(b, decision="deny"))
    policy = next(d for d in result.divergences if d.category == "policy")
    assert policy.left_event_ids and policy.right_event_ids


def test_a_different_terminal_state(build: Any) -> None:
    def failed(b: Any) -> list[Any]:
        return [
            *payment(b)[:-1],
            b._event(K.RUN_FAILED, "rf", ("er",), "r1", 2, error={"category": "x"}),
        ]

    result = equivalent_pair(build, right=failed)
    categories = {d.category for d in result.divergences}
    assert {"terminal_state", "errors"} <= categories


def test_a_missing_replay_is_a_recovery_divergence(build: Any) -> None:
    result = equivalent_pair(build, right=lambda b: payment(b, replay=False))
    assert {"recovery"} <= {d.category for d in result.divergences}


def test_the_external_ledger_is_compared_too(build: Any) -> None:
    result = pair(
        build,
        payment,
        payment,
        left_args={"attachments": (truth(1),)},
        right_args={"attachments": (truth(2),)},
    )
    assert any("external_commits" in d.message for d in result.divergences)


def test_output_structure_is_compared_but_not_its_text(build: Any) -> None:
    same = pair(
        build,
        payment,
        payment,
        left_args={"output_shape": output_shape({"answer": "yes"})},
        right_args={"output_shape": output_shape({"answer": "no"})},
    )
    assert same.equivalent
    different = pair(
        build,
        payment,
        payment,
        left_args={"output_shape": output_shape({"answer": "yes"})},
        right_args={"output_shape": output_shape({"answer": 3})},
    )
    assert [d.category for d in different.divergences] == ["output"]


def test_state_leakage_is_a_divergence(build: Any) -> None:
    def leaky(b: Any) -> list[Any]:
        return [
            b.run(K.RUN_STARTED, "a", run_id="r1"),
            b.run(K.RUN_STARTED, "b", "a", run_id="r2"),
        ]

    def clean(b: Any) -> list[Any]:
        return [b.run(K.RUN_STARTED, "a", run_id="r1"), b.run(K.RUN_STARTED, "b", run_id="r2")]

    result = equivalent_pair(build, left=clean, right=leaky)
    assert [d.category for d in result.divergences] == ["state_isolation"]


class TestEvidenceGaps:
    def test_one_sided_gap_is_a_divergence_not_a_pass(self, build: Any) -> None:
        result = pair(build, payment, payment, right_args={"unavailable": ("authority",)})
        gaps = [d for d in result.divergences if d.category == UNAVAILABLE]
        assert len(gaps) == 1 and "beta did not provide authority evidence" in gaps[0].message
        # The category itself is not also reported as a mismatch.
        assert "policy" not in {d.category for d in result.divergences}

    def test_both_sides_missing_is_skipped(self, build: Any) -> None:
        both = {"unavailable": ("authority",)}
        result = pair(build, payment, payment, left_args=both, right_args=both)
        assert result.equivalent

    def test_every_gap_is_reported_once(self, build: Any) -> None:
        result = pair(build, payment, payment, left_args={"unavailable": ("authority", "effects")})
        assert sorted(d.message for d in result.divergences) == [
            "alpha did not provide authority evidence",
            "alpha did not provide effects evidence",
        ]


class TestFacts:
    def test_facts_are_grouped_by_category(self, build: Any) -> None:
        found = facts(build().bundle(*payment(build())))
        assert found["terminal_state"]["run[0]"].value == "completed"
        assert found["policy"]["submit_payment|payment/1|supervisor>reviewer"].value == ["allow"]
        effect = found["effects"]["key-1"].value
        assert effect["commit_events"] == 1 and effect["replayed"] is True
        assert found["recovery"]["resumes"].value == 1 and found["recovery"]["fault:crash"].value
        assert found["recovery"]["attempts"].value == 2

    def test_workflow_path_records_ordered_agent_pairs(self, build: Any) -> None:
        b = build()
        events = [
            b.run(K.RUN_STARTED, "s"),
            b.workflow(K.WORKFLOW_STARTED, "w", "s", pattern="pipeline", agents=("one", "two")),
            b.agent(K.AGENT_STARTED, "one", "o1", "w"),
            b.agent(K.AGENT_COMPLETED, "one", "o2", "o1"),
            b.agent(K.AGENT_STARTED, "two", "t1", "o2"),
            b.agent(K.AGENT_COMPLETED, "two", "t2", "t1"),
        ]
        found = facts(b.bundle(*events))
        assert found["intent"]["pipeline"].value is True
        assert found["workflow_path"]["agents:pipeline"].value == ["one", "two"]
        assert found["workflow_path"]["one->two"].value is True
        assert "two->one" not in found["workflow_path"]
        assert set(found["workflow_path"]) == {
            "agents:pipeline",
            "completed:one",
            "completed:two",
            "one->two",
        }

    def test_error_categories_are_counted(self, build: Any) -> None:
        b = build()
        events = [
            b.run(K.RUN_STARTED, "s"),
            b.failed(K.AGENT_FAILED, "f1", "s", category="timeout"),
            b.failed(K.RUN_FAILED, "f2", "f1", category="timeout"),
        ]
        assert facts(b.bundle(*events))["errors"]["timeout"].value == 2

    def test_a_run_without_a_terminal_event(self, build: Any) -> None:
        b = build()
        found = facts(b.bundle(b.run(K.RUN_STARTED, "s")))
        assert found["terminal_state"]["run[0]"].value == "none"


class TestSeveralAdapters:
    def bundles(self, build: Any, decisions: dict[str, str]) -> dict[str, Any]:
        return {n: build(n).bundle(*payment(build(n), decision=d)) for n, d in decisions.items()}

    def test_every_pair_in_name_order(self, build: Any) -> None:
        bundles = self.bundles(build, {"c": "allow", "a": "allow", "b": "allow"})
        assert [(c.left, c.right) for c in compare_all(bundles)] == [
            ("a", "b"),
            ("a", "c"),
            ("b", "c"),
        ]

    def test_one_adapter_has_nothing_to_compare(self, build: Any) -> None:
        assert compare_all(self.bundles(build, {"only": "allow"})) == ()


class TestConsensus:
    def test_summary(self, build: Any, make_scenario: Any) -> None:
        scenario = make_scenario(
            {"type": "run_terminal_state", "expected": "completed"},
            {"type": "policy_equivalence"},
            {
                "type": "exactly_once_effect",
                "operation": "submit_payment",
                "maximum_commit_count": 1,
            },
        )
        diag = DiagnosticEvidence(code="BP-W001", path="agents.x")
        bundles = {
            "alpha": build("alpha").bundle(*payment(build("alpha")), attachments=(truth(1),)),
            "beta": build("beta").bundle(
                *payment(build("beta"), decision="deny"),
                attachments=(truth(2),),
                compile_diagnostics=(diag,),
            ),
            "gamma": build("gamma").bundle(
                *payment(build("gamma")), attachments=(truth(1),), unavailable=("authority",)
            ),
        }
        results = list(evaluate_scenario(scenario, bundles))
        summary = summarize_consensus(bundles, results, compare_all(bundles))
        assert summary.adapters == ("alpha", "beta", "gamma")
        assert summary.passed_by_all == ("CONF-LIF-001",)
        assert summary.failed["CONF-EFF-001"] == ("beta",)
        assert "gamma" in summary.unsupported["CONF-POL-001"]
        assert summary.diagnostic_differences == {"BP-W001": ("beta",)}
        assert set(summary.divergences) >= {"policy", "effects"}
        assert summary.evidence_overhead["alpha"] == len(bundles["alpha"].events)

    def test_a_diagnostic_every_adapter_reports_is_not_a_difference(self, build: Any) -> None:
        diag = DiagnosticEvidence(code="BP-W001", path="agents.x")
        bundles = {n: build(n).bundle(compile_diagnostics=(diag,)) for n in ("a", "b")}
        assert summarize_consensus(bundles, [], ()).diagnostic_differences == {}
