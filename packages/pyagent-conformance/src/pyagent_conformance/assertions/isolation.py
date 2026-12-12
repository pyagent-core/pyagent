"""CONF-ISO-001: repeated runs do not see each other."""

from __future__ import annotations

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.comparison.event_graph import find_state_leaks, state_records
from pyagent_conformance.models import EvidenceCategory
from pyagent_conformance.models.scenario import NoStateLeakage


@per_adapter(NoStateLeakage, "CONF-ISO-001", needs=lambda s: (EvidenceCategory.STATE,))
def no_state_leakage(spec: NoStateLeakage, view: AdapterView) -> Verdict:
    runs = view.graph.run_ids()
    if len(runs) < spec.repeat_count:
        return bad(
            f"{len(runs)} run(s) were recorded, not {spec.repeat_count}", expected=spec.repeat_count
        )
    if not any(state_records(e) for e in view.graph.events):
        return bad("no state was recorded, so isolation cannot be shown")
    leaks = find_state_leaks(view.graph)
    if leaks:
        return bad(
            "; ".join(leak.detail for leak in leaks),
            expected=0,
            observed=len(leaks),
            events=tuple(dict.fromkeys(i for leak in leaks for i in leak.event_ids)),
        )
    return ok(f"{len(runs)} runs shared no state", expected=0, observed=0)
