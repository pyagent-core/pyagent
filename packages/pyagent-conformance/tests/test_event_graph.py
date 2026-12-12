from __future__ import annotations

from typing import Any

import pytest

from pyagent_conformance.comparison.event_graph import EventGraph, find_state_leaks
from pyagent_conformance.models import EventKind
from pyagent_conformance.models.selector import EventSelector, parse_selector

K = EventKind


def test_happens_before_follows_causes_transitively(build: Any) -> None:
    b = build()
    graph = EventGraph(
        [
            b.run(K.RUN_STARTED, "a"),
            b.run(K.WORKFLOW_STARTED if False else K.RUN_COMPLETED, "c", "b"),
            b.run(K.RUN_COMPLETED, "b", "a"),
        ]
    )
    assert graph.happens_before("a", "c") and graph.happens_before("b", "c")
    assert not graph.happens_before("c", "a") and not graph.happens_before("a", "a")


def test_unrelated_events_are_concurrent_whatever_their_recorded_order(build: Any) -> None:
    b = build()
    root = b.run(K.RUN_STARTED, "root")
    left = b.agent(K.AGENT_STARTED, "l", "left", "root")
    right = b.agent(K.AGENT_STARTED, "r", "right", "root")
    for events in ([root, left, right], [right, root, left][::-1]):
        graph = EventGraph(events)
        assert graph.concurrent("left", "right")
        assert not graph.concurrent("left", "left")
        assert graph.happens_before("root", "left")


def test_ancestors_and_selection(build: Any) -> None:
    b = build()
    events = [
        b.run(K.RUN_STARTED, "s"),
        b.agent(K.AGENT_STARTED, "first", "f1", "s"),
        b.agent(K.AGENT_COMPLETED, "first", "f2", "f1"),
        b.agent(K.AGENT_STARTED, "second", "g1", "f2"),
    ]
    graph = EventGraph(events)
    assert [e.event_id for e in graph.ancestors("g1")] == ["s", "f1", "f2"]
    assert [e.event_id for e in graph.select(parse_selector("agent:second:started"))] == ["g1"]
    assert [e.event_id for e in graph.select(EventSelector(K.AGENT_STARTED))] == ["f1", "g1"]
    assert graph.of_kind(K.RUN_STARTED)[0].event_id == "s"
    assert graph.get("f2").kind is K.AGENT_COMPLETED


def test_cyclic_or_dangling_graphs_are_refused(build: Any) -> None:
    b = build()
    with pytest.raises(ValueError, match="unknown event"):
        EventGraph([b.run(K.RUN_STARTED, "a", "missing")])
    with pytest.raises(ValueError, match="cycle"):
        EventGraph([b.run(K.RUN_STARTED, "a", "b"), b.run(K.RUN_COMPLETED, "b", "a")])


def test_runs_are_grouped_in_order_of_appearance(build: Any) -> None:
    b = build()
    graph = EventGraph(
        [
            b.run(K.RUN_STARTED, "a", run_id="second"),
            b.run(K.RUN_STARTED, "b", run_id="first"),
            b.run(K.RUN_COMPLETED, "c", "a", run_id="second"),
        ]
    )
    assert graph.run_ids() == ["second", "first"]
    assert [e.event_id for e in graph.by_run()["second"]] == ["a", "c"]


@pytest.mark.parametrize(
    "text",
    ["agent:x", "agent::started", "agent:x:done", "run.exploded", "effect"],
)
def test_bad_selectors(text: str) -> None:
    with pytest.raises(ValueError):
        parse_selector(text)


def test_selector_round_trips_and_names_its_category() -> None:
    assert str(parse_selector("agent:a:b:completed")) == "agent:a:b:completed"
    assert parse_selector("agent:a:b:completed").actor_id == "a:b"
    assert str(parse_selector("effect.committed")) == "effect.committed"
    assert parse_selector("effect.committed").category.value == "effects"


class TestStateLeaks:
    def _run(self, b: Any, run_id: str, *state: dict[str, Any], n: int = 1) -> list[Any]:
        return [
            b.agent(K.AGENT_STARTED, "a", f"{run_id}-s", run_id=run_id, state=state),
        ]

    def test_independent_runs_are_clean(self, build: Any) -> None:
        b = build()
        events = [
            *self._run(b, "r1", b.state("agent", "memory", "write", "one")),
            *self._run(b, "r2", b.state("agent", "memory", "read", "empty")),
        ]
        assert find_state_leaks(EventGraph(events)) == []

    def test_reading_what_an_earlier_run_wrote(self, build: Any) -> None:
        b = build()
        events = [
            *self._run(b, "r1", b.state("agent", "memory", "write", "one")),
            *self._run(b, "r2", b.state("agent", "memory", "read", "one")),
        ]
        leaks = find_state_leaks(EventGraph(events))
        assert len(leaks) == 1 and leaks[0].run_id == "r2"
        assert "agent/memory" in leaks[0].detail

    def test_writing_first_makes_the_read_legitimate(self, build: Any) -> None:
        b = build()
        second = b.agent(
            K.AGENT_STARTED,
            "a",
            "r2-w",
            run_id="r2",
            state=(b.state("agent", "memory", "write", "one"),),
        )
        read = b.agent(
            K.AGENT_COMPLETED,
            "a",
            "r2-r",
            "r2-w",
            run_id="r2",
            state=(b.state("agent", "memory", "read", "one"),),
        )
        events = [*self._run(b, "r1", b.state("agent", "memory", "write", "one")), second, read]
        assert find_state_leaks(EventGraph(events)) == []

    def test_a_cause_in_another_run(self, build: Any) -> None:
        b = build()
        events = [
            b.run(K.RUN_STARTED, "a", run_id="r1"),
            b.run(K.RUN_STARTED, "b", "a", run_id="r2"),
        ]
        assert [leak.event_ids for leak in find_state_leaks(EventGraph(events))] == [("a", "b")]
