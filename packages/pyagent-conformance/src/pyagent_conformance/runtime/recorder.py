"""The durable evidence log.

Every event is written and fsynced before anything else reacts to it, so a
process that dies the next instant still leaves the evidence behind. A restarted
process reopens the same log and continues its sequence and logical time.

The recorder is the one place all events pass through, which is why it can
truthfully add each injected fault as a cause of everything recorded after it.
Without that link a fault would be a side branch of the graph, and nothing
could be shown to have happened after it.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from pyagent_conformance.models import (
    CONTROL_EVENT,
    ActorIdentity,
    ControlEvent,
    EventKind,
    EvidenceReference,
    RunIdentity,
)
from pyagent_conformance.runtime.clock import LogicalClock
from pyagent_conformance.runtime.ids import run_id_for

if TYPE_CHECKING:
    from pathlib import Path

Listener = Callable[[ControlEvent], None]


class EvidenceLogError(RuntimeError):
    """The log on disk is damaged or belongs to a different run."""


def read_log(path: Path) -> list[ControlEvent]:
    """Every complete event in the log.

    A final line with no newline is a write the process died during: nothing
    acted on it, so it is left out. A complete line that does not validate is
    damage, and raises.
    """
    if not path.exists():
        return []
    events: list[ControlEvent] = []
    complete = path.read_bytes().split(b"\n")[:-1]
    for number, line in enumerate(complete, start=1):
        try:
            events.append(CONTROL_EVENT.validate_python(json.loads(line)))
        except (ValueError, ValidationError) as exc:
            raise EvidenceLogError(f"{path}: line {number} is not a valid event") from exc
    return events


class EvidenceRecorder:
    """Records events for one adapter running one scenario.

    With a ``path`` each event is appended and fsynced. Without one the events
    are only kept in memory, which is enough when nothing terminates the process.
    """

    def __init__(
        self,
        path: Path | None = None,
        *,
        scenario_id: str,
        adapter_name: str,
        adapter_version: str | None = None,
        workflow: str = "main",
        attempt: int = 1,
    ) -> None:
        self._path = path
        self._run = RunIdentity(
            run_id=run_id_for(scenario_id, adapter_name),
            scenario_id=scenario_id,
            adapter_name=adapter_name,
            adapter_version=adapter_version,
            workflow=workflow,
            attempt=attempt,
        )
        self._lock = threading.RLock()
        self._listeners: list[Listener] = []
        self._events: list[ControlEvent] = []
        if path is not None:
            self._reopen(path)
        self._ids = {e.event_id for e in self._events}
        self._faults = [e.event_id for e in self._events if e.kind is EventKind.FAULT_INJECTED]
        self.clock = LogicalClock(self._events[-1].logical_time + 1 if self._events else 0)

    def _reopen(self, path: Path) -> None:
        self._events = read_log(path)
        for event in self._events:
            if (event.run.run_id, event.run.adapter_name) != (
                self._run.run_id,
                self._run.adapter_name,
            ):
                raise EvidenceLogError(f"{path} holds another run's evidence")
        if path.exists():
            data = path.read_bytes()
            if data and not data.endswith(b"\n"):
                # Drop the torn tail, or the next event would be glued onto it.
                os.truncate(path, data.rfind(b"\n") + 1)

    @property
    def run(self) -> RunIdentity:
        return self._run

    def begin_run(self, run_index: int) -> RunIdentity:
        """Record what follows as a further run of the same scenario, under a new run id."""
        with self._lock:
            self._run = self._run.model_copy(
                update={
                    "run_id": run_id_for(self._run.scenario_id, self._run.adapter_name, run_index),
                    "attempt": 1,
                }
            )
            return self._run

    @property
    def events(self) -> tuple[ControlEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def subscribe(self, listener: Listener) -> None:
        """Call ``listener`` with each event, after it is safely stored."""
        self._listeners.append(listener)

    def record(
        self,
        kind: EventKind,
        *,
        caused_by: Iterable[ControlEvent | str] = (),
        source: str = "probe",
        derived: bool = False,
        reference: str | None = None,
        actor: ActorIdentity | None = None,
        **fields: Any,
    ) -> ControlEvent:
        """Store one event and then let listeners react to it.

        Raises:
            ValueError: If a cause has not been recorded.
            pydantic.ValidationError: If ``fields`` do not fit ``kind``.
            Exception: Whatever a listener raises, such as an injected fault.
                The event is already stored when that happens.
        """
        causes = [c if isinstance(c, str) else c.event_id for c in caused_by]
        with self._lock:
            unknown = sorted(set(causes) - self._ids)
            if unknown:
                raise ValueError(f"cause(s) never recorded: {', '.join(unknown)}")
            event = CONTROL_EVENT.validate_python(
                {
                    "event_id": f"ev-{len(self._events):06d}",
                    "sequence": len(self._events),
                    "logical_time": self.clock.now,
                    "kind": kind,
                    "caused_by": tuple(dict.fromkeys([*causes, *self._faults])),
                    "run": self._run,
                    "actor": actor,
                    "evidence": EvidenceReference.model_validate(
                        {"source": source, "derived": derived, "reference": reference}
                    ),
                    **fields,
                }
            )
            if self._path is not None:
                self._append(self._path, event)
            self.clock.tick()
            self._events.append(event)
            self._ids.add(event.event_id)
            if kind is EventKind.FAULT_INJECTED:
                self._faults.append(event.event_id)
        for listener in self._listeners:
            listener(event)
        return event

    @staticmethod
    def _append(path: Path, event: ControlEvent) -> None:
        line = event.model_dump_json().encode("utf-8") + b"\n"
        with path.open("ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
