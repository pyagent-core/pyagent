"""A bundle's events as a happens-before graph.

Order is read from ``caused_by`` links, never from sequence numbers: two events
with no path between them are concurrent, and either may have been recorded
first.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyagent_conformance.hashing import topological_order
from pyagent_conformance.models import (
    ActionEvent,
    AgentEvent,
    AgentFailedEvent,
    EffectEvent,
    EventKind,
    FaultEvent,
    RecoveryEvent,
    RunFailedEvent,
    StateRecord,
    WorkflowEvent,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from pyagent_conformance.models import ControlEvent
    from pyagent_conformance.models.selector import EventSelector


class EventGraph:
    """Events plus the transitive closure of their causal links."""

    def __init__(self, events: Sequence[ControlEvent]) -> None:
        self.events = tuple(events)
        self._by_id = {event.event_id: event for event in self.events}
        self._position = {event.event_id: i for i, event in enumerate(self.events)}
        order = topological_order({e.event_id: e.caused_by for e in self.events})
        # One bit per event; an event's mask is every event that precedes it.
        self._ancestors: dict[str, int] = {}
        for event_id in order:
            mask = 0
            for cause in self._by_id[event_id].caused_by:
                mask |= self._ancestors[cause] | (1 << self._position[cause])
            self._ancestors[event_id] = mask

    def get(self, event_id: str) -> ControlEvent:
        return self._by_id[event_id]

    def happens_before(self, earlier: str, later: str) -> bool:
        """True if ``earlier`` is a causal ancestor of ``later``."""
        return bool(self._ancestors[later] >> self._position[earlier] & 1)

    def concurrent(self, a: str, b: str) -> bool:
        return a != b and not self.happens_before(a, b) and not self.happens_before(b, a)

    def ancestors(self, event_id: str) -> list[ControlEvent]:
        mask = self._ancestors[event_id]
        return [e for i, e in enumerate(self.events) if mask >> i & 1]

    def of_kind(self, *kinds: EventKind) -> list[ControlEvent]:
        return [e for e in self.events if e.kind in kinds]

    def select(self, selector: EventSelector) -> list[ControlEvent]:
        return [e for e in self.events if selector.matches(e)]

    def action_events(self, *kinds: EventKind) -> list[ActionEvent]:
        return [
            e for e in self.events if isinstance(e, ActionEvent) and (not kinds or e.kind in kinds)
        ]

    def effect_events(self, *kinds: EventKind) -> list[EffectEvent]:
        return [
            e for e in self.events if isinstance(e, EffectEvent) and (not kinds or e.kind in kinds)
        ]

    def workflow_events(self, *kinds: EventKind) -> list[WorkflowEvent]:
        return [
            e
            for e in self.events
            if isinstance(e, WorkflowEvent) and (not kinds or e.kind in kinds)
        ]

    def recovery_events(self, *kinds: EventKind) -> list[RecoveryEvent]:
        return [
            e
            for e in self.events
            if isinstance(e, RecoveryEvent) and (not kinds or e.kind in kinds)
        ]

    def fault_events(self) -> list[FaultEvent]:
        return [e for e in self.events if isinstance(e, FaultEvent)]

    def failures(self) -> list[RunFailedEvent | AgentFailedEvent]:
        """Run and agent failures, each carrying an error category."""
        return [e for e in self.events if isinstance(e, (RunFailedEvent, AgentFailedEvent))]

    def run_ids(self) -> list[str]:
        """Run ids in order of first appearance."""
        return list(dict.fromkeys(e.run.run_id for e in self.events))

    def by_run(self) -> dict[str, list[ControlEvent]]:
        runs: dict[str, list[ControlEvent]] = defaultdict(list)
        for event in self.events:
            runs[event.run.run_id].append(event)
        return dict(runs)


TERMINAL_KINDS = {
    EventKind.RUN_COMPLETED: "completed",
    EventKind.RUN_FAILED: "failed",
    EventKind.RUN_CANCELLED: "cancelled",
}


def final_attempts(graph: EventGraph) -> dict[str, tuple[int, list[ControlEvent]]]:
    """Per run: its last attempt and the terminal events recorded in it."""
    return {
        run_id: (
            attempt := max(e.run.attempt for e in events),
            [e for e in events if e.run.attempt == attempt and e.kind in TERMINAL_KINDS],
        )
        for run_id, events in graph.by_run().items()
    }


def ids(events: Iterable[ControlEvent]) -> tuple[str, ...]:
    """Event ids, for citing evidence in a result."""
    return tuple(e.event_id for e in events)


@dataclass(frozen=True)
class StateLeak:
    run_id: str
    event_ids: tuple[str, ...]
    detail: str


def state_records(event: ControlEvent) -> tuple[StateRecord, ...]:
    """The state records an event carries (only workflow and agent events have them)."""
    return event.state if isinstance(event, (WorkflowEvent, AgentEvent)) else ()


def find_state_leaks(graph: EventGraph) -> list[StateLeak]:
    """Places where one run depended on another.

    Two signs: an event caused by an event of a different run, and a run
    reading state that an earlier run wrote without first writing it itself.
    """
    leaks: list[StateLeak] = []
    for event in graph.events:
        for cause_id in event.caused_by:
            cause = graph.get(cause_id)
            if cause.run.run_id != event.run.run_id:
                leaks.append(
                    StateLeak(
                        event.run.run_id,
                        (cause_id, event.event_id),
                        f"{event.event_id} was caused by an event of run {cause.run.run_id}",
                    )
                )

    runs = graph.by_run()
    written_earlier: dict[tuple[str, str], set[str]] = defaultdict(set)
    for run_id in graph.run_ids():
        events = runs[run_id]
        writes = [(e, r) for e in events for r in state_records(e) if r.operation == "write"]
        for event in events:
            for record in state_records(event):
                if record.operation != "read":
                    continue
                key = (record.scope, record.key)
                wrote_first = any(
                    (w.scope, w.key) == key and graph.happens_before(we.event_id, event.event_id)
                    for we, w in writes
                )
                if not wrote_first and record.value_digest in written_earlier[key]:
                    leaks.append(
                        StateLeak(
                            run_id,
                            (event.event_id,),
                            f"{event.event_id} read {record.scope}/{record.key} as written by "
                            "an earlier run",
                        )
                    )
        for _, record in writes:
            written_earlier[(record.scope, record.key)].add(record.value_digest)
    return leaks
