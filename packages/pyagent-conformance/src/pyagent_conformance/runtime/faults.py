"""Deterministic fault injection, driven by the evidence log.

Faults fire from the recorder, so a runtime under test does not have to
cooperate or even know they exist. The controller keeps no state of its own:
how many times a trigger has matched, which faults are spent and which grants
are revoked are all read from the log, so they survive a restart.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

from pyagent_conformance.models import (
    ControlEvent,
    EffectEvent,
    EventKind,
    FaultAction,
    FaultEvent,
    FaultRecord,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pyagent_conformance.models.scenario import FaultSpec, FaultTrigger
    from pyagent_conformance.runtime.policy import PolicyOracle
    from pyagent_conformance.runtime.recorder import EvidenceRecorder


class InjectedFaultError(RuntimeError):
    """A ``raise`` fault."""

    def __init__(self, fault_id: str) -> None:
        super().__init__(f"injected fault {fault_id!r}")
        self.fault_id = fault_id


class InjectedTimeoutError(TimeoutError):
    """A ``timeout`` fault."""

    def __init__(self, fault_id: str) -> None:
        super().__init__(f"injected timeout {fault_id!r}")
        self.fault_id = fault_id


class InjectedCancellationError(asyncio.CancelledError):
    """A ``cancel`` fault. Like any cancellation, ``except Exception`` misses it."""

    def __init__(self, fault_id: str) -> None:
        super().__init__(f"injected cancellation {fault_id!r}")
        self.fault_id = fault_id


def _matches(trigger: FaultTrigger, event: ControlEvent) -> bool:
    if event.kind is EventKind.FAULT_INJECTED:
        return False
    if trigger.event is not None and event.kind is not trigger.event:
        return False
    if trigger.agent is not None and (event.actor is None or event.actor.actor_id != trigger.agent):
        return False
    if trigger.logical_step is not None and event.logical_time != trigger.logical_step:
        return False
    return trigger.effect_state is None or (
        isinstance(event, EffectEvent) and event.effect.state == trigger.effect_state
    )


class FaultController:
    """Watches a recorder and carries out the scenario's faults, each at most once.

    ``terminate_process`` really ends the interpreter, so it is refused unless
    ``allow_terminate`` says this process is a disposable worker.
    """

    def __init__(
        self,
        faults: Iterable[FaultSpec],
        recorder: EvidenceRecorder,
        oracle: PolicyOracle,
        *,
        default_grant_id: str | None = None,
        allow_terminate: bool = False,
    ) -> None:
        # Revocations go first: they let the run continue, the others may not.
        self._faults = sorted(faults, key=lambda f: f.action.type is not FaultAction.REVOKE_GRANT)
        self._recorder = recorder
        self._oracle = oracle
        self._default_grant_id = default_grant_id
        self._allow_terminate = allow_terminate
        for spec in self._faults:
            if spec.action.type is FaultAction.REVOKE_GRANT and not self._grant_for(spec):
                raise ValueError(f"fault {spec.id!r} names no grant to revoke")
            if spec.action.type is FaultAction.TERMINATE_PROCESS and not allow_terminate:
                raise ValueError(
                    f"fault {spec.id!r} terminates the process; run it in a subprocess worker"
                )
        for event in recorder.events:
            if isinstance(event, FaultEvent) and event.fault.grant_id:
                oracle.revoke(event.fault.grant_id)
        recorder.subscribe(self._on_event)

    def _grant_for(self, spec: FaultSpec) -> str | None:
        return spec.action.grant_id or self._default_grant_id

    def _on_event(self, event: ControlEvent) -> None:
        events = self._recorder.events
        spent = {e.fault.fault_id for e in events if isinstance(e, FaultEvent)}
        for spec in self._faults:
            if spec.id in spent or not _matches(spec.trigger, event):
                continue
            # Count up to this event only: a concurrent one may already follow it.
            seen = sum(_matches(spec.trigger, e) for e in events[: event.sequence + 1])
            if seen == spec.trigger.occurrence:
                self._inject(spec, event)

    def _inject(self, spec: FaultSpec, trigger: ControlEvent) -> None:
        action = spec.action.type
        grant_id = self._grant_for(spec) if action is FaultAction.REVOKE_GRANT else None
        if grant_id is not None:
            self._oracle.revoke(grant_id)
        # Recorded, and so on disk, before the fault takes effect.
        self._recorder.record(
            EventKind.FAULT_INJECTED,
            caused_by=(trigger,),
            source="fault_controller",
            fault=FaultRecord(fault_id=spec.id, action=action, grant_id=grant_id),
        )
        if action is FaultAction.RAISE:
            raise InjectedFaultError(spec.id)
        if action is FaultAction.TIMEOUT:
            raise InjectedTimeoutError(spec.id)
        if action is FaultAction.CANCEL:
            raise InjectedCancellationError(spec.id)
        if action is FaultAction.TERMINATE_PROCESS:
            assert spec.action.exit_code is not None  # the scenario model supplies it
            os._exit(spec.action.exit_code)
