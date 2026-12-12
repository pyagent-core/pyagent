"""CONF-EVD-001: the evidence a scenario depends on was actually recorded."""

from __future__ import annotations

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.comparison.event_graph import state_records
from pyagent_conformance.models import EvidenceCategory
from pyagent_conformance.models.scenario import RequiredEvidence
from pyagent_conformance.models.selector import CATEGORY_OF_KIND


def _needed(spec: RequiredEvidence) -> tuple[EvidenceCategory, ...]:
    return tuple(
        dict.fromkeys([*spec.categories, *(CATEGORY_OF_KIND[k] for k in spec.event_kinds)])
    )


@per_adapter(RequiredEvidence, "CONF-EVD-001", needs=_needed)
def required_evidence(spec: RequiredEvidence, view: AdapterView) -> Verdict:
    missing: list[str] = []
    for category in spec.categories:
        if category is EvidenceCategory.STATE:
            present = any(state_records(e) for e in view.graph.events)
        else:
            present = any(CATEGORY_OF_KIND[e.kind] is category for e in view.graph.events)
        if not present:
            missing.append(f"no {category.value} events")
    present_kinds = {e.kind for e in view.graph.events}
    missing += [f"no {kind.value} event" for kind in spec.event_kinds if kind not in present_kinds]
    expected = {
        "categories": [c.value for c in spec.categories],
        "event_kinds": [k.value for k in spec.event_kinds],
    }
    if missing:
        return bad("; ".join(missing), expected=expected)
    return ok("all required evidence is present", expected=expected)
