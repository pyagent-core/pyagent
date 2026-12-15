"""Small runtimes with known behavior, including deliberately broken ones.

A conformance check that has never been seen to fail proves nothing, so each
broken runtime here exists to make a specific assertion fail.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pyagent_blueprint.adapter import (
    AdapterEvent,
    AdapterEventType,
    AdapterResult,
    Capability,
    CompiledArtifact,
    CompileDiagnostic,
    EventEmitter,
    RuntimeAdapter,
    UnknownWorkflowError,
    get_event_sink,
    get_execution_context,
)
from pyagent_blueprint.diagnostics import RECOVERY_UNSUPPORTED

from pyagent_conformance.hashing import digest

if TYPE_CHECKING:
    from pyagent_blueprint.ir import BlueprintIR

E = AdapterEventType


def state(operation: str, value: str, key: str = "last") -> dict[str, str]:
    return {
        "scope": "memory",
        "key": key,
        "operation": operation,
        "value_digest": digest(value),
    }


class Quiet(RuntimeAdapter):
    """Reports nothing about itself, and its ``run`` takes no observation arguments."""

    name = "quiet"
    capabilities = Capability.NONE
    output: Any = "quiet answer"

    def compile(self, ir: BlueprintIR) -> CompiledArtifact:
        return CompiledArtifact(
            handle=None, intent={name: wf.pattern for name, wf in ir.workflows.items()}
        )

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str
    ) -> AdapterResult:
        if workflow not in compiled.intent:
            raise UnknownWorkflowError(workflow)
        return AdapterResult(output=self.output)


class QuietFailing(Quiet):
    name = "quiet_failing"

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str
    ) -> AdapterResult:
        raise ValueError("no")


class QuietNotJson(Quiet):
    name = "quiet_not_json"
    output = object()


class QuietCompileFails(Quiet):
    name = "quiet_compile_fails"

    def compile(self, ir: BlueprintIR) -> CompiledArtifact:
        raise RuntimeError("cannot compile")


class QuietSlow(Quiet):
    name = "quiet_slow"

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str
    ) -> AdapterResult:
        await asyncio.sleep(30)
        return AdapterResult(output="late")


class QuietCancelled(Quiet):
    name = "quiet_cancelled"

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str
    ) -> AdapterResult:
        raise asyncio.CancelledError


class QuietWithDiagnostics(Quiet):
    name = "quiet_with_diagnostics"

    def compile(self, ir: BlueprintIR) -> CompiledArtifact:
        artifact = super().compile(ir)
        artifact.diagnostics.append(
            CompileDiagnostic(RECOVERY_UNSUPPORTED, "workflows.main.recovery", "not enforced")
        )
        return artifact


class Eventful(RuntimeAdapter):
    """Reports a faithful event stream. Subclasses break it in one specific way."""

    name = "eventful"
    capabilities = Capability.RUNTIME_EVENTS | Capability.SCRIPTED_MODEL
    agents: tuple[str, ...] = ("writer",)
    answer = "an answer"
    fail_agent: str | None = None
    skip_events = False
    drop_workflow_terminal = False
    extra_event_types: tuple[str, ...] = ()
    with_state = False
    leak_state = False
    leave_agent_open = False

    def __init__(self) -> None:
        self._remembered = "empty"
        self._runs = 0

    def compile(self, ir: BlueprintIR) -> CompiledArtifact:
        return CompiledArtifact(
            handle=None, intent={name: wf.pattern for name, wf in ir.workflows.items()}
        )

    async def run(
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        if workflow not in compiled.intent:
            raise UnknownWorkflowError(workflow)
        events = EventEmitter(None if self.skip_events else get_event_sink(kwargs), workflow)
        context = get_execution_context(kwargs)
        script = context.scripted_responses() if context else None
        self._runs += 1

        extra = {"state": self._state_for_run()} if self.with_state else {}
        events.emit(
            E.WORKFLOW_STARTED, pattern=compiled.intent[workflow], agents=list(self.agents), **extra
        )
        for kind in self.extra_event_types:
            events.emit(kind)
        output = self.answer
        for agent in self.agents:
            events.emit(E.AGENT_STARTED, agent)
            if agent == self.fail_agent:
                events.emit(E.AGENT_FAILED, agent, error="AgentBoom")
                events.emit(E.WORKFLOW_FAILED, error="AgentBoom")
                raise RuntimeError("agent failed")
            output = script.next() if script else self.answer
            if not self.leave_agent_open:
                events.emit(E.AGENT_COMPLETED, agent)
        if not self.drop_workflow_terminal:
            events.emit(E.WORKFLOW_COMPLETED)
        return AdapterResult(output=output)

    def _state_for_run(self) -> list[dict[str, str]]:
        read = self._remembered if self.leak_state else "empty"
        written = f"written by run {self._runs}"
        if self.leak_state:
            self._remembered = written
        return [state("read", read), state("write", written)]


class EventfulTwoAgents(Eventful):
    name = "eventful_two"
    agents = ("first", "second")


class EventfulIsolated(Eventful):
    """Reports the state it touches, and keeps nothing between runs."""

    name = "eventful_isolated"
    with_state = True


class EventfulLeaking(Eventful):
    """Reports state it reads, which is what the previous run wrote."""

    name = "eventful_leaking"
    with_state = True
    leak_state = True


class EventfulSilent(Eventful):
    """Declares RUNTIME_EVENTS and then reports nothing."""

    name = "eventful_silent"
    skip_events = True


class EventfulNoTerminal(Eventful):
    """Never reports that the workflow ended."""

    name = "eventful_no_terminal"
    drop_workflow_terminal = True


class EventfulNeverFinishesAnAgent(Eventful):
    name = "eventful_open_agent"
    leave_agent_open = True


class EventfulFailing(Eventful):
    name = "eventful_failing"
    fail_agent = "writer"


class EventfulUnknownEvents(Eventful):
    name = "eventful_unknown_events"
    extra_event_types = ("vendor.custom",)


class EventfulIgnoresScript(Eventful):
    """Claims SCRIPTED_MODEL and answers from its own head."""

    name = "eventful_ignores_script"
    answer = "its own answer"

    async def run(
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        kwargs.pop("pyagent_execution_context", None)
        return await super().run(compiled, workflow, input_, **kwargs)


class EventfulBadEvents(Eventful):
    """Reports events a consumer should not trust: a nameless agent and bad state."""

    name = "eventful_bad_events"

    async def run(
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        sink = get_event_sink(kwargs)
        assert sink is not None
        sink.emit(AdapterEvent(E.WORKFLOW_COMPLETED))
        sink.emit(AdapterEvent(E.WORKFLOW_STARTED, payload={"pattern": "single"}))
        sink.emit(AdapterEvent(E.WORKFLOW_STARTED, payload={"pattern": "single"}))
        sink.emit(AdapterEvent(E.AGENT_STARTED, agent_name=""))
        sink.emit(AdapterEvent(E.AGENT_COMPLETED, agent_name="ghost"))
        sink.emit(AdapterEvent(E.AGENT_COMPLETED, agent_name=""))
        sink.emit(AdapterEvent(E.AGENT_STARTED, agent_name="a", payload={"state": [{"x": 1}]}))
        sink.emit(AdapterEvent(E.AGENT_STARTED, agent_name="a"))
        sink.emit(AdapterEvent(E.AGENT_FAILED, agent_name="a"))
        sink.emit(AdapterEvent(E.WORKFLOW_FAILED))
        sink.emit(AdapterEvent(E.WORKFLOW_FAILED))
        sink.emit(AdapterEvent(E.WORKFLOW_COMPLETED))
        return AdapterResult(output="x")


ALL = {
    cls.name: cls
    for cls in (
        Quiet,
        QuietFailing,
        QuietNotJson,
        QuietCompileFails,
        QuietSlow,
        QuietCancelled,
        QuietWithDiagnostics,
        Eventful,
        EventfulTwoAgents,
        EventfulIsolated,
        EventfulLeaking,
        EventfulSilent,
        EventfulNoTerminal,
        EventfulFailing,
        EventfulNeverFinishesAnAgent,
        EventfulUnknownEvents,
        EventfulIgnoresScript,
        EventfulBadEvents,
    )
}
