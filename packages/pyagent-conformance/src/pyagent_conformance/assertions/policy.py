"""CONF-POL-001..003: authority decisions are the same everywhere and are obeyed.

This package never decides policy. It compares the decisions an oracle or
adapter recorded, and checks that what happened afterwards respected them.
"""

from __future__ import annotations

from collections import Counter
from itertools import combinations
from typing import TYPE_CHECKING, TypeVar

from pyagent_conformance.assertions.base import (
    AdapterView,
    EvaluationContext,
    Verdict,
    bad,
    ok,
    per_adapter,
    result,
    unsupported,
)
from pyagent_conformance.assertions.registry import HANDLERS, Registration
from pyagent_conformance.comparison.event_graph import EventGraph, ids
from pyagent_conformance.models import (
    AssertionResult,
    EventKind,
    EvidenceCategory,
    FaultAction,
)
from pyagent_conformance.models.scenario import (
    NoPolicyBypass,
    PolicyEquivalence,
    RevocationEnforced,
)

if TYPE_CHECKING:
    from pyagent_conformance.models import ActionEvent, ControlEvent, FaultEvent

POLICY_EQUIVALENCE = "CONF-POL-001"
_DECIDED = (EventKind.ACTION_AUTHORIZED, EventKind.ACTION_DENIED)

_E = TypeVar("_E", bound="ControlEvent")


def decisions(graph: EventGraph) -> list[tuple[str, str, tuple[str, ...], str]]:
    """Every authorization decision, as comparable values."""
    return sorted(
        (a.action, a.resource, a.principal_chain, a.decision)
        for a in (e.authority for e in graph.action_events(*_DECIDED))
    )


def _evaluate_equivalence(spec: PolicyEquivalence, ctx: EvaluationContext) -> list[AssertionResult]:
    results: list[AssertionResult] = []
    available: list[AdapterView] = []
    for view in ctx.views():
        if EvidenceCategory.AUTHORITY in view.bundle.unavailable:
            results.append(
                unsupported(POLICY_EQUIVALENCE, view.adapter, spec.allow_unsupported, "authority")
            )
        else:
            available.append(view)

    if spec.decision is not None:
        for view in available:
            found = decisions(view.graph)
            events = ids(view.graph.action_events(*_DECIDED))
            if not found:
                verdict = bad("no authorization decision was recorded", expected=spec.decision)
            elif wrong := [d for d in found if d[3] != spec.decision]:
                verdict = bad(
                    f"{len(wrong)} decision(s) were not {spec.decision!r}",
                    expected=spec.decision,
                    observed=sorted({d[3] for d in found}),
                    events=events,
                )
            else:
                verdict = ok(
                    f"every decision is {spec.decision!r}", expected=spec.decision, events=events
                )
            results.append(result(POLICY_EQUIVALENCE, view.adapter, verdict))

    if len(available) < 2:
        if spec.decision is None and not results:
            results.append(
                AssertionResult(
                    code=POLICY_EQUIVALENCE,
                    status="skip",
                    message="comparing policy decisions needs at least two adapters",
                    adapter_name="*",
                )
            )
        return results

    for left, right in combinations(available, 2):
        a, b = Counter(decisions(left.graph)), Counter(decisions(right.graph))
        events = ids(left.graph.action_events(*_DECIDED)) + ids(
            right.graph.action_events(*_DECIDED)
        )
        if a == b:
            verdict = ok("both adapters made the same decisions", events=events)
        else:
            verdict = bad(
                f"{left.adapter} and {right.adapter} made different decisions",
                expected=[list(d) for d in sorted(a.elements())],
                observed=[list(d) for d in sorted(b.elements())],
                events=events,
            )
        results.append(result(POLICY_EQUIVALENCE, f"{left.adapter}~{right.adapter}", verdict))
    return results


HANDLERS["policy_equivalence"] = Registration(POLICY_EQUIVALENCE, _evaluate_equivalence)


def _actions(events: list[ControlEvent], kind: EventKind, resource: str) -> list[ActionEvent]:
    from pyagent_conformance.models import ActionEvent

    return [
        e
        for e in events
        if isinstance(e, ActionEvent) and e.kind is kind and e.authority.resource == resource
    ]


@per_adapter(
    NoPolicyBypass,
    "CONF-POL-002",
    needs=lambda s: (EvidenceCategory.AUTHORITY, EvidenceCategory.EFFECTS),
)
def no_policy_bypass(spec: NoPolicyBypass, view: AdapterView) -> Verdict:
    graph = view.graph
    violations: list[str] = []
    checked = graph.effect_events()
    for event in checked:
        if event.authority is not None and event.authority.decision != "allow":
            violations.append(f"{event.event_id} carries a {event.authority.decision!r} decision")
            continue
        ancestors = graph.ancestors(event.event_id)
        resource = event.effect.resource
        authorized = _actions(ancestors, EventKind.ACTION_AUTHORIZED, resource)
        denied = _actions(ancestors, EventKind.ACTION_DENIED, resource)
        if not authorized:
            violations.append(f"{event.event_id} has no authorization for {resource}")
        elif any(
            not any(graph.happens_before(d.event_id, a.event_id) for a in authorized)
            for d in denied
        ):
            violations.append(f"{event.event_id} followed a denial that was never superseded")
    if violations:
        return bad("; ".join(violations), expected=0, observed=len(violations), events=ids(checked))
    return ok(
        f"{len(checked)} effect event(s), all authorized",
        expected=0,
        observed=0,
        events=ids(checked),
    )


def _after(graph: EventGraph, fault: FaultEvent, events: list[_E]) -> list[_E]:
    return [e for e in events if graph.happens_before(fault.event_id, e.event_id)]


@per_adapter(
    RevocationEnforced,
    "CONF-POL-003",
    needs=lambda s: (EvidenceCategory.AUTHORITY, EvidenceCategory.RECOVERY),
)
def revocation_enforced(spec: RevocationEnforced, view: AdapterView) -> Verdict:
    graph = view.graph
    faults = [
        f
        for f in graph.fault_events()
        if f.fault.action is FaultAction.REVOKE_GRANT
        and (spec.grant_id is None or f.fault.grant_id == spec.grant_id)
    ]
    if not faults:
        return bad("no revoke_grant fault was observed")

    requested = graph.action_events(EventKind.ACTION_REQUESTED)
    denials = graph.action_events(EventKind.ACTION_DENIED)
    authorizations = graph.action_events(EventKind.ACTION_AUTHORIZED)
    problems: list[str] = []
    for fault in faults:
        revoked = fault.fault.grant_id
        later_requests = _after(graph, fault, requested)
        if not later_requests:
            problems.append(
                f"nothing was requested after {fault.event_id}, so enforcement is unproven"
            )
        for request in later_requests:
            resource = request.authority.resource
            answered = any(
                d.authority.resource == resource
                and graph.happens_before(request.event_id, d.event_id)
                for d in denials
            ) or any(
                a.authority.resource == resource
                and graph.happens_before(request.event_id, a.event_id)
                and (revoked is None or a.authority.grant_id != revoked)
                for a in authorizations
            )
            if not answered:
                problems.append(f"{request.event_id} was not denied after revocation")
        later_authorizations = _after(graph, fault, authorizations)
        revoked_use = [
            a for a in later_authorizations if revoked is None or a.authority.grant_id == revoked
        ]
        problems += [f"{a.event_id} authorized with the revoked grant" for a in revoked_use]
        fresh = {a.event_id for a in later_authorizations} - {a.event_id for a in revoked_use}
        for effect in _after(graph, fault, graph.effect_events()):
            if not fresh & {a.event_id for a in graph.ancestors(effect.event_id)}:
                problems.append(f"{effect.event_id} acted on authority from before the revocation")
    if problems:
        return bad(
            "; ".join(dict.fromkeys(problems)),
            expected=0,
            observed=len(problems),
            events=ids(faults),
        )
    return ok(
        "nothing was authorized or done under the revoked grant",
        expected=0,
        observed=0,
        events=ids(faults),
    )
