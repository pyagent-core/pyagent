"""Turn the events an adapter reports about its own run into control events.

An adapter's events say what happened but not what caused what. The causal
links recorded here are structural, and each event is marked ``derived`` to
say so: an agent starts inside its workflow, finishes after it started, and the
workflow and run end after everything before them. Order between agents is
not claimed unless the probe knows the runtime runs them one after another,
because an adapter that ran them in parallel would be misrepresented.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from pyagent_conformance.models import (
    ActorIdentity,
    ControlEvent,
    ErrorRecord,
    EventKind,
    IntentRecord,
    StateRecord,
)

if TYPE_CHECKING:
    from pyagent_blueprint.adapter import AdapterEvent

    from pyagent_conformance.runtime.recorder import EvidenceRecorder

_SOURCE = "adapter_event"


class AdapterEventObserver:
    """An ``AdapterEventSink`` that records one run's events.

    Nothing is invented: an event the adapter did not report is not recorded,
    and an event type this package does not know is only counted.
    """

    def __init__(
        self,
        recorder: EvidenceRecorder,
        run_started: ControlEvent,
        *,
        default_pattern: str,
        ordered: bool = False,
    ) -> None:
        self._recorder = recorder
        self._default_pattern = default_pattern
        self._ordered = ordered
        self._last_finished: ControlEvent | None = None
        self._workflow_started: ControlEvent | None = None
        self._intent = IntentRecord(pattern=default_pattern)
        self._open: dict[str, ControlEvent] = {}
        self._leaves: dict[str, ControlEvent] = {run_started.event_id: run_started}
        self._run_started = run_started
        self.unmapped: list[str] = []
        self.problems: list[str] = []
        self.saw_state = False
        self.saw_workflow_started = False
        self.workflow_terminal = False

    @property
    def leaves(self) -> tuple[ControlEvent, ...]:
        """Events nothing has followed yet, in the order they were recorded."""
        return tuple(sorted(self._leaves.values(), key=lambda e: e.sequence))

    def emit(self, event: AdapterEvent) -> None:
        handler = _HANDLERS.get(event.event_type)
        if handler is None:
            self.unmapped.append(event.event_type)
            return
        handler(self, event)

    def _record(
        self, kind: EventKind, caused_by: list[ControlEvent], **fields: Any
    ) -> ControlEvent:
        recorded = self._recorder.record(
            kind, caused_by=caused_by, source=_SOURCE, derived=True, **fields
        )
        for cause in caused_by:
            self._leaves.pop(cause.event_id, None)
        self._leaves[recorded.event_id] = recorded
        return recorded

    def _parent(self) -> ControlEvent:
        return self._workflow_started or self._run_started

    def _state(self, event: AdapterEvent) -> tuple[StateRecord, ...]:
        raw = event.payload.get("state")
        if not raw:
            return ()
        try:
            records = tuple(StateRecord.model_validate(item) for item in raw)
        except (ValidationError, TypeError):
            self.problems.append(f"{event.event_type} carried state that is not valid")
            return ()
        self.saw_state = True
        return records

    def _workflow_started_event(self, event: AdapterEvent) -> None:
        if self._workflow_started is not None:
            self.problems.append("more than one workflow.started")
            return
        pattern = event.payload.get("pattern")
        agents = event.payload.get("agents") or ()
        self._intent = IntentRecord(
            pattern=pattern if isinstance(pattern, str) and pattern else self._default_pattern,
            agents=tuple(str(a) for a in agents) if isinstance(agents, (list, tuple)) else (),
        )
        self.saw_workflow_started = True
        self._workflow_started = self._record(
            EventKind.WORKFLOW_STARTED,
            [self._run_started],
            intent=self._intent,
            state=self._state(event),
        )

    def _workflow_completed_event(self, event: AdapterEvent) -> None:
        if self._workflow_started is None:
            self.problems.append("workflow.completed without workflow.started")
            return
        if self.workflow_terminal:
            self.problems.append("more than one workflow terminal event")
            return
        self.workflow_terminal = True
        self._record(
            EventKind.WORKFLOW_COMPLETED,
            list(self.leaves),
            intent=self._intent,
            state=self._state(event),
        )

    def _workflow_failed_event(self, event: AdapterEvent) -> None:
        # The control vocabulary has no workflow failure: the run's own terminal
        # event carries it. Only the end of the workflow is noted.
        if self.workflow_terminal:
            self.problems.append("more than one workflow terminal event")
        self.workflow_terminal = True

    def _agent_started_event(self, event: AdapterEvent) -> None:
        if not event.agent_name:
            self.unmapped.append(event.event_type)
            return
        if event.agent_name in self._open:
            self.problems.append(f"agent {event.agent_name!r} started twice without finishing")
        # An ordered runtime starts each agent after the previous one finished.
        parent = self._last_finished if self._ordered and self._last_finished else self._parent()
        self._open[event.agent_name] = self._record(
            EventKind.AGENT_STARTED,
            [parent],
            actor=_agent(event.agent_name),
            state=self._state(event),
        )

    def _agent_finished(self, event: AdapterEvent, kind: EventKind, **fields: Any) -> None:
        name = event.agent_name
        if not name:
            self.unmapped.append(event.event_type)
            return
        started = self._open.pop(name, None)
        if started is None:
            self.problems.append(f"agent {name!r} finished without starting")
        self._last_finished = self._record(
            kind, [started or self._parent()], actor=_agent(name), **fields
        )

    def _agent_completed_event(self, event: AdapterEvent) -> None:
        self._agent_finished(event, EventKind.AGENT_COMPLETED, state=self._state(event))

    def _agent_failed_event(self, event: AdapterEvent) -> None:
        category = event.payload.get("error")
        self._agent_finished(
            event,
            EventKind.AGENT_FAILED,
            error=ErrorRecord(category=str(category) if category else "unknown"),
        )

    def finish(self) -> list[str]:
        """Problems with the run's events as a whole, once the run is over."""
        problems = list(self.problems)
        if self._open:
            problems.append(f"agents never finished: {sorted(self._open)}")
        if self.saw_workflow_started and not self.workflow_terminal:
            problems.append("workflow.started was never followed by a workflow terminal event")
        return problems


def _agent(name: str) -> ActorIdentity:
    return ActorIdentity(actor_id=name, actor_type="agent")


_HANDLERS = {
    "workflow.started": AdapterEventObserver._workflow_started_event,
    "workflow.completed": AdapterEventObserver._workflow_completed_event,
    "workflow.failed": AdapterEventObserver._workflow_failed_event,
    "agent.started": AdapterEventObserver._agent_started_event,
    "agent.completed": AdapterEventObserver._agent_completed_event,
    "agent.failed": AdapterEventObserver._agent_failed_event,
}
