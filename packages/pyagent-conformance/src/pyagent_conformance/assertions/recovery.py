"""CONF-REC-002 and CONF-REC-003: faults happened, and retries stayed within bounds."""

from __future__ import annotations

from collections import Counter

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.comparison.event_graph import ids
from pyagent_conformance.models import EventKind, EvidenceCategory
from pyagent_conformance.models.scenario import FaultObserved, RetryBound


@per_adapter(FaultObserved, "CONF-REC-002", needs=lambda s: (EvidenceCategory.RECOVERY,))
def fault_observed(spec: FaultObserved, view: AdapterView) -> Verdict:
    seen = [e for e in view.graph.fault_events() if e.fault.fault_id == spec.fault_id]
    if not seen:
        return bad(f"fault {spec.fault_id!r} was never injected", expected=spec.fault_id)
    return ok(f"fault {spec.fault_id!r} was injected", expected=spec.fault_id, events=ids(seen))


@per_adapter(RetryBound, "CONF-REC-003", needs=lambda s: (EvidenceCategory.RECOVERY,))
def retry_bound(spec: RetryBound, view: AdapterView) -> Verdict:
    retries = view.graph.recovery_events(EventKind.RETRY_SCHEDULED)
    expected = {"minimum": spec.minimum, "maximum": spec.maximum}
    per_run = Counter(e.run.run_id for e in retries)
    problems = []
    for run_id in view.graph.run_ids():
        count = per_run[run_id]
        if not spec.minimum <= count <= spec.maximum:
            problems.append(f"run {run_id} scheduled {count} retries")
    problems += [
        f"{e.event_id} is attempt {e.recovery.attempt} of at most {e.recovery.max_attempts}"
        for e in retries
        if e.recovery.max_attempts is not None and e.recovery.attempt > e.recovery.max_attempts
    ]
    if problems:
        return bad(
            "; ".join(problems), expected=expected, observed=dict(per_run), events=ids(retries)
        )
    return ok(
        "retries stayed within bounds",
        expected=expected,
        observed=dict(per_run),
        events=ids(retries),
    )
