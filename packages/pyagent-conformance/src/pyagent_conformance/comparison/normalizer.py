"""Reduce a bundle to the facts two runtimes must agree on.

Left out on purpose, because runtimes may differ in them without differing in
behavior: event ids and counts, recording order, timing, checkpoint counts,
adapter names and versions, and the text of the output. Kept, because they are
behavior: terminal states, the workflow's intent and material path, every
authority decision, every effect and its commit count, retries, faults,
error categories, state isolation and the output's structure.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any, NamedTuple

from pyagent_conformance.comparison.event_graph import (
    TERMINAL_KINDS,
    EventGraph,
    final_attempts,
    find_state_leaks,
    ids,
)
from pyagent_conformance.models import EventKind, EvidenceCategory
from pyagent_conformance.models.ground_truth import GroundTruthEffects

if TYPE_CHECKING:
    from pyagent_conformance.models import ControlEvent, EvidenceBundle

#: Comparison category -> evidence the probe must have observed to compare it.
CATEGORY_EVIDENCE: dict[str, EvidenceCategory | None] = {
    "terminal_state": EvidenceCategory.LIFECYCLE,
    "errors": EvidenceCategory.LIFECYCLE,
    "intent": EvidenceCategory.INTENT,
    "workflow_path": EvidenceCategory.AGENTS,
    "policy": EvidenceCategory.AUTHORITY,
    "effects": EvidenceCategory.EFFECTS,
    "recovery": EvidenceCategory.RECOVERY,
    "state_isolation": EvidenceCategory.STATE,
    "output": None,
}


class Fact(NamedTuple):
    value: Any
    events: tuple[str, ...]


Facts = dict[str, dict[str, Fact]]


def facts(bundle: EvidenceBundle) -> Facts:
    """Every comparable fact in ``bundle``, grouped by comparison category."""
    graph = EventGraph(bundle.events)
    out: Facts = {category: {} for category in CATEGORY_EVIDENCE}

    for index, (_, terminals) in enumerate(final_attempts(graph).values()):
        state = (
            "none"
            if not terminals
            else "multiple"
            if len(terminals) > 1
            else TERMINAL_KINDS[terminals[0].kind]
        )
        out["terminal_state"][f"run[{index}]"] = Fact(state, ids(terminals))

    for event in graph.workflow_events(EventKind.WORKFLOW_STARTED):
        intent = event.intent
        out["intent"].setdefault(intent.pattern, Fact(True, ids([event])))
        # Which agents a workflow names is agent evidence: a runtime that does not
        # report agents is unavailable in that category, not different in intent.
        out["workflow_path"].setdefault(
            f"agents:{intent.pattern}", Fact(list(intent.agents), ids([event]))
        )

    _workflow_path(graph, out["workflow_path"])
    _policy(graph, out["policy"])
    _effects(graph, bundle, out["effects"])

    for kind, name in (
        (EventKind.RETRY_SCHEDULED, "retries"),
        (EventKind.RESUME_STARTED, "resumes"),
    ):
        found = graph.of_kind(kind)
        out["recovery"][name] = Fact(len(found), ids(found))
    out["recovery"]["attempts"] = Fact(max((e.run.attempt for e in graph.events), default=0), ())
    for fault in graph.fault_events():
        out["recovery"][f"fault:{fault.fault.fault_id}"] = Fact(True, ids([fault]))

    errors = graph.failures()
    for category, count in Counter(e.error.category for e in errors).items():
        out["errors"][category] = Fact(
            count, ids(e for e in errors if e.error.category == category)
        )

    leaks = find_state_leaks(graph)
    out["state_isolation"]["leaks"] = Fact(
        len(leaks), tuple(i for leak in leaks for i in leak.event_ids)
    )

    if bundle.output_schema_digest is not None:
        out["output"]["shape"] = Fact(bundle.output_schema_digest, ())
    return out


def _workflow_path(graph: EventGraph, out: dict[str, Fact]) -> None:
    started = graph.of_kind(EventKind.AGENT_STARTED)
    completed = graph.of_kind(EventKind.AGENT_COMPLETED)
    for event in completed:
        out[f"completed:{_actor(event)}"] = Fact(True, ids([event]))
    for done in completed:
        for begun in started:
            if (
                done.run.run_id == begun.run.run_id
                and _actor(done) != _actor(begun)
                and graph.happens_before(done.event_id, begun.event_id)
            ):
                out[f"{_actor(done)}->{_actor(begun)}"] = Fact(True, ids([done, begun]))


def _actor(event: ControlEvent) -> str:
    return event.actor.actor_id if event.actor else ""


def _policy(graph: EventGraph, out: dict[str, Fact]) -> None:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for event in graph.action_events(EventKind.ACTION_AUTHORIZED, EventKind.ACTION_DENIED):
        a = event.authority
        grouped[f"{a.action}|{a.resource}|{'>'.join(a.principal_chain)}"].append(event)
    for key, events in grouped.items():
        out[key] = Fact(sorted(e.authority.decision for e in events), ids(events))


def _effects(graph: EventGraph, bundle: EvidenceBundle, out: dict[str, Fact]) -> None:
    by_key: dict[str, list[Any]] = defaultdict(list)
    for event in graph.effect_events():
        by_key[event.effect.idempotency_key].append(event)
    truth = GroundTruthEffects.from_attachments(bundle.attachments)
    external = {o.idempotency_key: o.commits for o in truth.effects} if truth else {}
    for key in sorted(set(by_key) | set(external)):
        events = by_key.get(key, [])
        committed = [e for e in events if e.kind is EventKind.EFFECT_COMMITTED]
        value: dict[str, Any] = {
            "operations": sorted({e.effect.operation for e in events}),
            "payloads": sorted({e.effect.payload_digest for e in events}),
            "commit_events": len(committed),
            "max_commit_count": max((e.effect.commit_count for e in events), default=0),
            "replayed": any(e.kind is EventKind.EFFECT_REPLAYED for e in events),
        }
        if key in external:
            value["external_commits"] = external[key]
        out[key] = Fact(value, ids(events))
