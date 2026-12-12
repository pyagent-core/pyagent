from __future__ import annotations

from typing import Any

import pytest

from pyagent_conformance.hashing import canonical_json, digest, graph_signatures
from pyagent_conformance.models import EnvironmentEvidence, EventKind


def test_canonical_json_orders_keys_and_normalizes_numbers() -> None:
    assert canonical_json({"b": 1.0, "a": -0.0, "c": 2.5}) == b'{"a":0,"b":1,"c":2.5}'
    assert digest({"a": 1, "b": [1, 2]}) == digest({"b": (1.0, 2), "a": 1})
    assert digest(True) != digest(1)


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_non_finite_numbers_are_rejected(value: float) -> None:
    with pytest.raises(ValueError, match="NaN"):
        canonical_json(value)


@pytest.mark.parametrize("value", [{1: "a"}, {"a": object()}, {"a": {1, 2}}, b"bytes"])
def test_non_json_values_are_rejected_not_repred(value: Any) -> None:
    with pytest.raises(TypeError):
        canonical_json(value)


def test_graph_signature_ignores_ids_but_not_shape() -> None:
    content = {"a": "root", "b": "left", "c": "right"}
    forked = graph_signatures(content, {"a": (), "b": ("a",), "c": ("a",)})
    renamed = graph_signatures(
        {"z": "right", "y": "root", "x": "left"}, {"z": ("y",), "y": (), "x": ("y",)}
    )
    chained = graph_signatures(content, {"a": (), "b": ("a",), "c": ("b",)})
    assert forked == renamed
    assert forked != chained


def test_graph_signature_distinguishes_which_twin_caused_both_children() -> None:
    content = {"p": "parent", "q": "parent", "x": "child", "y": "child"}
    split = graph_signatures(content, {"p": (), "q": (), "x": ("p",), "y": ("q",)})
    joined = graph_signatures(content, {"p": (), "q": (), "x": ("p",), "y": ("p",)})
    assert split != joined


def test_long_causal_chain_does_not_recurse() -> None:
    ids = [str(i) for i in range(5000)]
    causes = {node: ((ids[i - 1],) if i else ()) for i, node in enumerate(ids)}
    assert len(graph_signatures({node: node for node in ids}, causes)) == 5000


@pytest.mark.parametrize(
    "causes", [{"a": ("b",), "b": ("a",)}, {"a": ("missing",)}], ids=["cycle", "dangling"]
)
def test_broken_causal_graphs_are_rejected(causes: dict[str, tuple[str, ...]]) -> None:
    with pytest.raises(ValueError):
        graph_signatures(dict.fromkeys(causes, 1), causes)


def _fan_out(make_event: Any, order: tuple[str, str], **extra: Any) -> list[Any]:
    start = make_event(EventKind.RUN_STARTED, "start")
    agents = [
        make_event(
            EventKind.AGENT_STARTED,
            f"{name}-started",
            "start",
            actor={"actor_id": name, "actor_type": "agent"},
            sequence=position,
            **extra,
        )
        for position, name in enumerate(order, 1)
    ]
    return [start, *agents]


def test_concurrent_events_may_be_recorded_in_any_order(make_event: Any, seal: Any) -> None:
    first = seal(*_fan_out(make_event, ("left", "right")))
    second = seal(*reversed(_fan_out(make_event, ("right", "left"))))
    assert first.canonical_digest == second.canonical_digest


def test_digest_ignores_ids_timing_run_id_versions_paths_and_environment(
    make_event: Any, seal: Any
) -> None:
    first = seal(make_event(EventKind.RUN_STARTED, "a", evidence={"source": "probe"}))
    second = seal(
        make_event(
            EventKind.RUN_STARTED,
            "b",
            sequence=9,
            logical_time=99,
            run={
                "run_id": "3f6c",
                "scenario_id": "demo",
                "adapter_name": "pyagent",
                "adapter_version": "9.9",
                "workflow": "main",
            },
            evidence={"source": "probe", "reference": "/tmp/x1/trace.jsonl"},
        ),
        adapter_version="9.9",
        environment=EnvironmentEvidence(
            python_version="3.13.1", platform="darwin", packages={"langgraph": "1.0"}
        ),
    )
    assert first.canonical_digest == second.canonical_digest


def test_diagnostic_wording_does_not_change_the_digest(seal: Any) -> None:
    def bundle(code: str, detail: str) -> str:
        diagnostic = {"code": code, "path": "workflows.main", "detail": detail}
        return str(seal(compile_diagnostics=(diagnostic,)).canonical_digest)

    assert bundle("a", "object at 0x1") == bundle("a", "object at 0x2")
    assert bundle("a", "") != bundle("b", "")


def test_digest_changes_with_behavior(make_event: Any, seal: Any) -> None:
    start = make_event(EventKind.RUN_STARTED, "start")
    commit = make_event(EventKind.EFFECT_COMMITTED, "c1", "start")
    again = make_event(EventKind.EFFECT_COMMITTED, "c2", "c1")
    unlinked = make_event(EventKind.EFFECT_COMMITTED, "c1")
    attempt_two = make_event(
        EventKind.EFFECT_COMMITTED,
        "c1",
        "start",
        run={
            "run_id": "run-1",
            "scenario_id": "demo",
            "adapter_name": "pyagent",
            "workflow": "main",
            "attempt": 2,
        },
    )
    digests = {
        bundle.canonical_digest
        for bundle in (
            seal(start, commit),
            seal(start, commit, again),
            seal(start, unlinked),
            seal(start, attempt_two),
            seal(start, commit, result_digest=digest("done")),
            seal(start, commit, unavailable=("effects",)),
        )
    }
    assert len(digests) == 6
