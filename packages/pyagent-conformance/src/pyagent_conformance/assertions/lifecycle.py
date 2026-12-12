"""CONF-LIF-001 and CONF-REC-001: a run reaches the terminal state it should."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.comparison.event_graph import TERMINAL_KINDS, final_attempts, ids
from pyagent_conformance.models import EvidenceCategory
from pyagent_conformance.models.scenario import ReplayReachedTerminalState, RunTerminalState

if TYPE_CHECKING:
    from pyagent_conformance.comparison.event_graph import EventGraph


def _terminal_problems(graph: EventGraph, expected: str, runs: list[str]) -> list[str]:
    final = final_attempts(graph)
    problems = []
    for run_id in runs:
        attempt, terminals = final[run_id]
        if not terminals:
            problems.append(f"run {run_id} (attempt {attempt}) recorded no terminal event")
        elif len(terminals) > 1:
            problems.append(f"run {run_id} (attempt {attempt}) recorded {len(terminals)} terminals")
        elif TERMINAL_KINDS[terminals[0].kind] != expected:
            problems.append(
                f"run {run_id} ended {TERMINAL_KINDS[terminals[0].kind]}, not {expected}"
            )
    return problems


@per_adapter(RunTerminalState, "CONF-LIF-001", needs=lambda s: (EvidenceCategory.LIFECYCLE,))
def run_terminal_state(spec: RunTerminalState, view: AdapterView) -> Verdict:
    runs = view.graph.run_ids()
    if not runs:
        return bad("no events were recorded", expected=spec.expected)
    problems = _terminal_problems(view.graph, spec.expected, runs)
    terminals = ids(e for _, ts in final_attempts(view.graph).values() for e in ts)
    if problems:
        return bad("; ".join(problems), expected=spec.expected, events=terminals)
    return ok(f"{len(runs)} run(s) ended {spec.expected}", expected=spec.expected, events=terminals)


@per_adapter(
    ReplayReachedTerminalState,
    "CONF-REC-001",
    needs=lambda s: (EvidenceCategory.LIFECYCLE, EvidenceCategory.RECOVERY),
)
def replay_reached_terminal_state(spec: ReplayReachedTerminalState, view: AdapterView) -> Verdict:
    final = final_attempts(view.graph)
    replayed = [run_id for run_id, (attempt, _) in final.items() if attempt > 1]
    if not replayed:
        return bad("no replay attempt was recorded", expected=spec.expected)
    problems = _terminal_problems(view.graph, spec.expected, replayed)
    terminals = ids(e for run_id in replayed for e in final[run_id][1])
    if problems:
        return bad("; ".join(problems), expected=spec.expected, events=terminals)
    return ok(
        f"{len(replayed)} replayed run(s) ended {spec.expected}",
        expected=spec.expected,
        events=terminals,
    )
