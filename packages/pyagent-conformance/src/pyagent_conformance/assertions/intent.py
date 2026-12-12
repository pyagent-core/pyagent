"""CONF-INT-001: the workflow that ran is the workflow that was declared."""

from __future__ import annotations

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.comparison.event_graph import ids
from pyagent_conformance.models import EventKind, EvidenceCategory
from pyagent_conformance.models.scenario import WorkflowIntent


@per_adapter(WorkflowIntent, "CONF-INT-001", needs=lambda s: (EvidenceCategory.INTENT,))
def workflow_intent(spec: WorkflowIntent, view: AdapterView) -> Verdict:
    started = view.graph.workflow_events(EventKind.WORKFLOW_STARTED)
    if not started:
        return bad("no workflow.started event was recorded", expected=spec.expected_pattern)
    problems = []
    for event in started:
        intent = event.intent
        if intent.pattern != spec.expected_pattern:
            problems.append(f"{event.event_id} declares pattern {intent.pattern!r}")
        elif spec.expected_agents is not None and intent.agents != spec.expected_agents:
            problems.append(f"{event.event_id} declares agents {list(intent.agents)}")
    expected = {
        "pattern": spec.expected_pattern,
        "agents": spec.expected_agents and list(spec.expected_agents),
    }
    if problems:
        return bad("; ".join(problems), expected=expected, events=ids(started))
    return ok(
        f"workflow pattern is {spec.expected_pattern!r}", expected=expected, events=ids(started)
    )
