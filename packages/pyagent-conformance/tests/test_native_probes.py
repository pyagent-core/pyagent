"""PyAgent and LangGraph under one scenario, and what order-aware probes add."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import fakes
import pytest

from pyagent_conformance.loader import load_scenario
from pyagent_conformance.probes import (
    GenericProbe,
    LangGraphProbe,
    ProbeOptions,
    PyAgentProbe,
    discover_probe_classes,
    probe_for,
)
from pyagent_conformance.runner import run_scenario

EXAMPLE = Path(__file__).parent.parent / "examples" / "pipeline-cross-runtime" / "scenario.yaml"
PIPELINE = """\
api_version: pyagent/v1
metadata: {name: p, version: 0.1.0}
providers: {primary: {model: mock}}
agents:
  writer: {prompt: "Write.", provider: primary}
  reviewer: {prompt: "Review.", provider: primary}
workflows:
  main:
    pattern: pipeline
    agents:
      stages: {writer: writer, reviewer: reviewer}
"""
ORDER = {
    "type": "happens_before",
    "before": "agent:writer:completed",
    "after": "agent:reviewer:started",
}


class OrderedProbe(GenericProbe):
    def runs_agents_in_order(self, pattern: str) -> bool:
        return True


def statuses(run: Any, adapter: str) -> dict[str, str]:
    return {a.code: a.status for a in run.report.assertions if a.adapter_name == adapter}


class TestPatternAwareness:
    @pytest.mark.parametrize(
        ("pattern", "ordered"),
        [("single", True), ("pipeline", True), ("fan_out_fan_in", False), ("debate", False)],
    )
    def test_pyagent_orders_only_sequential_patterns(self, pattern: str, ordered: bool) -> None:
        assert PyAgentProbe("pyagent").runs_agents_in_order(pattern) is ordered

    def test_langgraph_always_runs_a_linear_chain(self) -> None:
        assert LangGraphProbe("langgraph").runs_agents_in_order("anything")

    def test_both_are_registered_as_plugins(self) -> None:
        found = discover_probe_classes()
        assert found["pyagent"] is PyAgentProbe
        assert found["langgraph"] is LangGraphProbe
        assert type(probe_for("langgraph")) is LangGraphProbe

    def test_the_generic_probe_claims_no_order(self) -> None:
        assert GenericProbe("x").runs_agents_in_order("pipeline") is False


class TestOrderedEvidence:
    async def test_a_later_agent_is_caused_by_the_one_before(self, write_scenario: Any) -> None:
        loaded = write_scenario(ORDER, blueprint=PIPELINE)
        probe = OrderedProbe("eventful_two", fakes.EventfulTwoAgents)
        bundle = await probe.observe(loaded, ProbeOptions())
        by_id = {e.event_id: e for e in bundle.events}
        second = next(e for e in bundle.events if e.actor and e.actor.actor_id == "second")
        assert [by_id[c].kind.value for c in second.caused_by] == ["agent.completed"]
        assert by_id[second.caused_by[0]].actor.actor_id == "first"  # type: ignore[union-attr]

    def test_an_unordered_probe_cannot_show_order(self, write_scenario: Any) -> None:
        class Writer(fakes.EventfulReviewerFirst):
            name = "eventful_ordered"
            agents = ("writer", "reviewer")

        loaded = write_scenario(ORDER, blueprint=PIPELINE, adapters=("eventful_ordered",))
        run = run_scenario(loaded, adapters={"eventful_ordered": Writer})
        assert statuses(run, "eventful_ordered") == {"CONF-CAU-001": "fail"}

    def test_an_ordered_probe_shows_the_right_order(self, write_scenario: Any) -> None:
        class Writer(fakes.EventfulReviewerFirst):
            name = "eventful_ordered"
            agents = ("writer", "reviewer")

        loaded = write_scenario(ORDER, blueprint=PIPELINE, adapters=("eventful_ordered",))
        probe = OrderedProbe("eventful_ordered", Writer)
        run = run_scenario(loaded, probes={"eventful_ordered": probe})
        assert statuses(run, "eventful_ordered") == {"CONF-CAU-001": "pass"}

    def test_the_wrong_order_is_caught(self, write_scenario: Any) -> None:
        loaded = write_scenario(ORDER, blueprint=PIPELINE, adapters=("eventful_reviewer_first",))
        probe = OrderedProbe("eventful_reviewer_first", fakes.EventfulReviewerFirst)
        run = run_scenario(loaded, probes={"eventful_reviewer_first": probe})
        assert statuses(run, "eventful_reviewer_first") == {"CONF-CAU-001": "fail"}


class TestCrossRuntimeComparison:
    def test_pyagent_and_langgraph_preserve_the_same_behavior(self) -> None:
        pytest.importorskip("pyagent_patterns")
        pytest.importorskip("langgraph")
        run = run_scenario(load_scenario(EXAMPLE))
        assert run.passed, run.report.assertions
        assert run.report.summary.passed == 12
        (pair,) = run.report.pairwise_comparisons
        assert (pair.left, pair.right, pair.equivalent) == ("langgraph", "pyagent", True)
        kinds = {n: [e.kind for e in b.events] for n, b in run.bundles.items()}
        assert kinds["langgraph"] == kinds["pyagent"]
        assert {b.result_digest for b in run.bundles.values()} == {
            run.bundles["pyagent"].result_digest
        }

    def test_a_runtime_that_drops_an_agent_diverges_from_a_faithful_one(
        self, write_scenario: Any
    ) -> None:
        loaded = write_scenario(
            {"type": "run_terminal_state", "expected": "completed"},
            blueprint=PIPELINE,
            adapters=("eventful_two", "eventful_drops_an_agent"),
        )
        run = run_scenario(
            loaded,
            adapters={
                "eventful_two": fakes.EventfulTwoAgents,
                "eventful_drops_an_agent": fakes.EventfulDropsAnAgent,
            },
        )
        (pair,) = run.report.pairwise_comparisons
        assert not pair.equivalent
        assert {d.category for d in pair.divergences} == {"workflow_path"}

    def test_comparison_needs_no_langgraph_when_it_is_absent(self, write_scenario: Any) -> None:
        loaded = write_scenario(
            {"type": "run_terminal_state", "expected": "completed"}, adapters=("not_installed_rt",)
        )
        run = run_scenario(loaded)
        assert run.report.adapters[0].reason == "the adapter is not installed"
