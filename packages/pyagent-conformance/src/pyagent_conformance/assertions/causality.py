"""CONF-CAU-001 and CONF-CAU-002: what happened before what.

Order is read from causal links only. Events with no path between them are
concurrent and are never required to appear in one order.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.comparison.event_graph import ids
from pyagent_conformance.models.scenario import CausalChain, HappensBefore
from pyagent_conformance.models.selector import parse_selector

if TYPE_CHECKING:
    from pyagent_conformance.models import EvidenceCategory


def _needs(*texts: str) -> tuple[EvidenceCategory, ...]:
    return tuple(dict.fromkeys(parse_selector(t).category for t in texts))


@per_adapter(HappensBefore, "CONF-CAU-001", needs=lambda s: _needs(s.before, s.after))
def happens_before(spec: HappensBefore, view: AdapterView) -> Verdict:
    before = view.graph.select(parse_selector(spec.before))
    after = view.graph.select(parse_selector(spec.after))
    expected = {"before": spec.before, "after": spec.after}
    for text, matches in ((spec.before, before), (spec.after, after)):
        if not matches:
            return bad(f"no event matches {text!r}", expected=expected)
    orphans = [
        a
        for a in after
        if not any(view.graph.happens_before(b.event_id, a.event_id) for b in before)
    ]
    evidence = ids([*before, *after])
    if orphans:
        return bad(
            f"{spec.after!r} is not causally after {spec.before!r} at: "
            + ", ".join(e.event_id for e in orphans),
            expected=expected,
            events=evidence,
        )
    return ok(f"{spec.before!r} happens before {spec.after!r}", expected=expected, events=evidence)


@per_adapter(CausalChain, "CONF-CAU-002", needs=lambda s: _needs(*s.required))
def causal_chain(spec: CausalChain, view: AdapterView) -> Verdict:
    selectors = [parse_selector(text) for text in spec.required]
    expected = list(spec.required)
    levels: list[dict[str, str | None]] = []  # event id -> the earlier link it follows
    frontier = view.graph.select(selectors[0])
    if not frontier:
        return bad(f"no event matches {spec.required[0]!r}", expected=expected)
    levels.append({e.event_id: None for e in frontier})
    for position, selector in enumerate(selectors[1:], start=1):
        reached: dict[str, str | None] = {}
        for event in view.graph.select(selector):
            predecessor = next(
                (p for p in frontier if view.graph.happens_before(p.event_id, event.event_id)), None
            )
            if predecessor is not None:
                reached[event.event_id] = predecessor.event_id
        if not reached:
            return bad(
                f"no {spec.required[position]!r} event follows the chain "
                + " -> ".join(spec.required[:position]),
                expected=expected,
                observed=expected[:position],
            )
        levels.append(reached)
        frontier = [view.graph.get(event_id) for event_id in reached]
    witness = [next(iter(levels[-1]))]
    for level in reversed(levels[1:]):
        witness.append(str(level[witness[-1]]))
    return ok("the full chain is present", expected=expected, events=tuple(reversed(witness)))
