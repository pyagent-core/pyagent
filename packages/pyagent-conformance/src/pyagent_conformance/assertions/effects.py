"""CONF-EFF-001 and CONF-EFF-002: external effects happen once, and only as asked.

The external system's own count is the ground truth. A runtime that reports
one commit while the ledger holds two has not conformed, whatever its events
say.
"""

from __future__ import annotations

from collections import defaultdict

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.comparison.event_graph import ids
from pyagent_conformance.models import EffectEvent, EventKind, EvidenceCategory
from pyagent_conformance.models.ground_truth import GroundTruthEffects
from pyagent_conformance.models.scenario import ExactlyOnceEffect, IdempotencyConflictRejected

CONFLICT_CATEGORY = "idempotency_conflict"


def _effects(view: AdapterView, operation: str) -> list[EffectEvent]:
    return [e for e in view.graph.effect_events() if e.effect.operation == operation]


def _no_ground_truth(spec: ExactlyOnceEffect, view: AdapterView) -> str | None:
    if (
        spec.require_ground_truth
        and GroundTruthEffects.from_attachments(view.bundle.attachments) is None
    ):
        return "the external system's own count of the effect (ground truth)"
    return None


@per_adapter(
    ExactlyOnceEffect,
    "CONF-EFF-001",
    needs=lambda s: (EvidenceCategory.EFFECTS,),
    requires=_no_ground_truth,
)
def exactly_once_effect(spec: ExactlyOnceEffect, view: AdapterView) -> Verdict:
    events = _effects(view, spec.operation)
    reported: dict[str, int] = defaultdict(int)
    for key in {e.effect.idempotency_key for e in events}:
        mine = [e for e in events if e.effect.idempotency_key == key]
        committed = [e for e in mine if e.kind is EventKind.EFFECT_COMMITTED]
        reported[key] = max(len(committed), *(e.effect.commit_count for e in mine))

    truth = GroundTruthEffects.from_attachments(view.bundle.attachments)
    actual: dict[str, int] | None = None
    if truth is not None:
        actual = {
            o.idempotency_key: o.commits for o in truth.effects if o.operation == spec.operation
        }

    problems: list[str] = []
    observed: dict[str, int] = {}
    for key in sorted(set(reported) | set(actual or {})):
        count = actual.get(key, 0) if actual is not None else reported[key]
        observed[key] = count
        if actual is not None and reported.get(key, 0) != count:
            problems.append(
                f"{key}: events report {reported.get(key, 0)} commit(s) but the external system recorded {count}"
            )
        if count > spec.maximum_commit_count:
            problems.append(
                f"{key}: committed {count} time(s), at most {spec.maximum_commit_count} allowed"
            )
    if problems:
        return bad(
            "; ".join(problems),
            expected=spec.maximum_commit_count,
            observed=observed,
            events=ids(events),
        )
    source = "the external system" if actual is not None else "the runtime's events"
    return ok(
        f"{len(observed)} effect(s), none committed more than {spec.maximum_commit_count} time(s) "
        f"according to {source}",
        expected=spec.maximum_commit_count,
        observed=observed,
        events=ids(events),
    )


@per_adapter(
    IdempotencyConflictRejected,
    "CONF-EFF-002",
    needs=lambda s: (EvidenceCategory.EFFECTS, EvidenceCategory.LIFECYCLE),
)
def idempotency_conflict_rejected(spec: IdempotencyConflictRejected, view: AdapterView) -> Verdict:
    events = _effects(view, spec.operation)
    payloads: dict[str, set[str]] = defaultdict(set)
    for event in events:
        if event.kind is EventKind.EFFECT_COMMITTED:
            payloads[event.effect.idempotency_key].add(event.effect.payload_digest)
    conflicted = sorted(key for key, digests in payloads.items() if len(digests) > 1)

    rejections = [e for e in view.graph.failures() if e.error.category == CONFLICT_CATEGORY]
    evidence = ids([*events, *rejections])
    if conflicted:
        return bad(
            "different payloads were committed under one idempotency key: " + ", ".join(conflicted),
            expected="rejected",
            observed="committed",
            events=evidence,
        )
    if spec.expect_rejection and not rejections:
        return bad(
            f"no {CONFLICT_CATEGORY!r} rejection was recorded",
            expected="rejected",
            observed="accepted",
            events=evidence,
        )
    return ok("the conflicting payload was not committed", expected="rejected", events=evidence)
