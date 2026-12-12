"""RuntimeAdapter contract: the framework-agnostic execution boundary.

`pyagent_blueprint` core (schema, ir, loader, validator, differ, renderer)
has ZERO imports on any agent-execution framework. Adapters are the only
place `pyagent_patterns`, `langgraph`, `crewai`, etc. may be imported, and
they're discovered via entry points — core never imports an adapter
package directly.

Design constraints (do not violate when adding new adapters):
- `compile()` returns `Any`, opaque to core.
- `run()` is always awaitable from the caller's perspective, even for
  natively-sync SDKs (the adapter wraps its own sync call internally).
- Streaming, native tool-calling, partial-workflow execution, and
  round-trip export/import are `Capability` flags, never required methods.
- `compile()` may return `CompileDiagnostic`s alongside the compiled
  object — every governance feature declared in the blueprint (routing,
  budget, SLA, memory tier, recovery, guardrails, checkpoints) must be
  either honored or reported via a stable `diagnostics.py` code. Silent
  drops are a contract violation.
"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Flag, StrEnum, auto
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence

    from pyagent_blueprint.diagnostics import DiagnosticCode
    from pyagent_blueprint.ir import BlueprintIR


class Capability(Flag):
    """Optional features an adapter may or may not support.

    Core only ever requires COMPILE + RUN (i.e. the two abstract methods
    below). Everything else is negotiated at runtime via these flags so
    the contract never assumes a graph, async streaming, or native
    tool-calling exists.
    """

    NONE = 0
    STREAMING = auto()
    NATIVE_TOOL_CALLING = auto()
    SYNC_EXECUTION = auto()  # some SDKs are sync-only
    PARTIAL_WORKFLOW_RUN = auto()  # can run a subset of a workflow (debugging)
    ROUND_TRIP = auto()  # can export back to a BlueprintIR losslessly for shared constructs
    RUNTIME_EVENTS = auto()  # emits AdapterEvents to the sink passed to run()
    SCRIPTED_MODEL = auto()  # answers from AdapterExecutionContext.model_script


@dataclass(frozen=True)
class CompileDiagnostic:
    """A single structured diagnostic emitted during `compile()`.

    Attributes:
        code: A stable `DiagnosticCode` from `diagnostics.py`.
        path: Dotted path into the blueprint that triggered this
            diagnostic, e.g. ``"workflows.support.recovery"``.
        detail: Adapter-specific human-readable detail.
    """

    code: DiagnosticCode
    path: str
    detail: str = ""


@dataclass
class CompiledArtifact:
    """Result of `compile()`: the opaque native handle plus diagnostics.

    Attributes:
        handle: Opaque, framework-native compiled object. Core never
            inspects this — that's the whole point of the abstraction.
        diagnostics: Every governance feature the blueprint declared that
            this adapter could NOT honor, as structured diagnostics.
            Empty means every declared feature was either honored or not
            applicable to this blueprint.
        intent: Optional map of workflow name -> original pattern name,
            preserved so pattern intent survives even when an adapter
            lowers a named pattern (e.g. "debate") to a generic graph.
    """

    handle: Any
    diagnostics: list[CompileDiagnostic] = field(default_factory=list)
    intent: dict[str, str] = field(default_factory=dict)


class AdapterResult:
    """Normalized result envelope.

    Every adapter must map its native return shape into this, so callers
    never branch on adapter identity (e.g. never special-case "if adapter
    is LangGraph, read `.raw['messages'][-1]`").
    """

    def __init__(self, output: Any, raw: Any = None, usage: dict[str, Any] | None = None) -> None:
        self.output = output  # the primary answer, always present
        self.raw = raw  # adapter-native object, for advanced users
        self.usage = usage or {}  # tokens/cost if the adapter can report it

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return f"AdapterResult(output={self.output!r}, usage={self.usage!r})"


EVENT_SINK_KWARG = "pyagent_event_sink"
EXECUTION_CONTEXT_KWARG = "pyagent_execution_context"


class AdapterEventType(StrEnum):
    """Events an adapter declaring `Capability.RUNTIME_EVENTS` emits from `run()`.

    A run is one ``WORKFLOW_STARTED``, any number of agent start/finish
    pairs, then exactly one of ``WORKFLOW_COMPLETED`` or ``WORKFLOW_FAILED``.
    """

    WORKFLOW_STARTED = "workflow.started"
    WORKFLOW_COMPLETED = "workflow.completed"
    WORKFLOW_FAILED = "workflow.failed"
    AGENT_STARTED = "agent.started"
    AGENT_COMPLETED = "agent.completed"
    AGENT_FAILED = "agent.failed"


@dataclass(frozen=True)
class AdapterEvent:
    """One thing an adapter observed about its own run.

    Attributes:
        event_type: Normally an `AdapterEventType` value. Other strings are
            allowed so an adapter can report native events; consumers must
            treat unknown types as opaque.
        sequence: Position within the run, if the adapter numbers events.
        agent_name: Agent involved, or "".
        workflow_name: Workflow being run, or "".
        payload: Event-specific, JSON-compatible data. Keep raw prompts and
            model output out of it: observers may persist events.
    """

    event_type: str
    sequence: int | None = None
    agent_name: str = ""
    workflow_name: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class AdapterEventSink(Protocol):
    """Receives `AdapterEvent`s. An exception from `emit` propagates into `run()`."""

    def emit(self, event: AdapterEvent) -> None: ...


class ScriptExhaustedError(RuntimeError):
    """A scripted model was asked for more responses than the script holds."""


class ScriptedResponses:
    """Hands out scripted model responses in order, one per model call.

    Create one per `run()` so that runs never share a position.
    """

    def __init__(self, responses: Sequence[str], *, repeat_last: bool = False) -> None:
        self._responses = tuple(responses)
        self._repeat_last = repeat_last
        self._position = 0

    @property
    def calls(self) -> int:
        return self._position

    def next(self) -> str:
        if self._position < len(self._responses):
            response = self._responses[self._position]
        elif self._repeat_last and self._responses:
            response = self._responses[-1]
        else:
            raise ScriptExhaustedError(
                f"the model script has {len(self._responses)} response(s) but "
                f"call {self._position + 1} was made"
            )
        self._position += 1
        return response


@dataclass(frozen=True)
class AdapterExecutionContext:
    """Optional inputs a harness can give `run()`; adapters use what they support.

    Attributes:
        model_script: Responses to return from model calls instead of calling
            a model. Honored only by adapters declaring `Capability.SCRIPTED_MODEL`.
            An empty script is a script: the first model call fails.
        repeat_last: Keep returning the last scripted response once exhausted.
        seed: Seed for any randomness the adapter controls.
        callbacks: Framework-native callback objects, passed through opaquely
            by adapters that can use them.
    """

    model_script: tuple[str, ...] | None = None
    repeat_last: bool = False
    seed: int | None = None
    callbacks: tuple[Any, ...] = ()

    def scripted_responses(self) -> ScriptedResponses | None:
        """A fresh cursor over the script, or None when there is no script."""
        if self.model_script is None:
            return None
        return ScriptedResponses(self.model_script, repeat_last=self.repeat_last)


def get_event_sink(kwargs: Mapping[str, Any]) -> AdapterEventSink | None:
    """The event sink passed to `run()`, if any.

    Raises:
        TypeError: If a sink was passed but has no ``emit`` method.
    """
    sink = kwargs.get(EVENT_SINK_KWARG)
    if sink is None:
        return None
    if not isinstance(sink, AdapterEventSink):
        raise TypeError(f"{EVENT_SINK_KWARG} must have an emit(event) method")
    return sink


def get_execution_context(kwargs: Mapping[str, Any]) -> AdapterExecutionContext | None:
    """The execution context passed to `run()`, if any.

    Raises:
        TypeError: If something other than an `AdapterExecutionContext` was passed.
    """
    context = kwargs.get(EXECUTION_CONTEXT_KWARG)
    if context is None:
        return None
    if not isinstance(context, AdapterExecutionContext):
        raise TypeError(f"{EXECUTION_CONTEXT_KWARG} must be an AdapterExecutionContext")
    return context


class EventEmitter:
    """Numbers and forwards events for one `run()`. Does nothing without a sink.

    Typical use inside an adapter::

        events = EventEmitter(get_event_sink(kwargs), workflow)
        events.emit(AdapterEventType.WORKFLOW_STARTED, pattern="pipeline")
    """

    def __init__(self, sink: AdapterEventSink | None, workflow_name: str) -> None:
        self._sink = sink
        self._workflow_name = workflow_name
        self._sequence = 0

    def emit(
        self, event_type: AdapterEventType | str, agent_name: str = "", **payload: Any
    ) -> None:
        if self._sink is None:
            return
        event = AdapterEvent(
            event_type=str(event_type),
            sequence=self._sequence,
            agent_name=agent_name,
            workflow_name=self._workflow_name,
            payload=payload,
        )
        self._sequence += 1
        self._sink.emit(event)


class UnknownWorkflowError(Exception):
    """Raised by `RuntimeAdapter.run()`/`stream()` for an unresolvable workflow name.

    Adapters MUST raise this (not let an internal AttributeError/KeyError
    leak through) so callers get one documented, catchable error type
    regardless of which adapter is installed.
    """


class RuntimeAdapter(ABC):
    """Compiles a framework-agnostic `BlueprintIR` into a runnable object
    native to a specific agent framework, and executes it.

    Deliberately minimal: only `compile` and `run` are required. This is
    the lowest common denominator across graph-based (LangGraph),
    turn-based (AutoGen), role-based (CrewAI), handoff-based (OpenAI
    Agents SDK), event-driven (Semantic Kernel), and hand-rolled loop
    runtimes.
    """

    name: str
    capabilities: Capability = Capability.NONE

    @abstractmethod
    def compile(self, ir: BlueprintIR) -> CompiledArtifact:
        """Compile a `BlueprintIR` into a `CompiledArtifact`.

        Must report every governance feature it cannot honor via
        `CompiledArtifact.diagnostics` — never drop one silently.
        """

    @abstractmethod
    async def run(
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        """Execute a compiled workflow.

        Adapters that are natively sync (`Capability.SYNC_EXECUTION`) wrap
        their own sync call internally (e.g. via `asyncio.to_thread`) —
        callers of `RuntimeAdapter` always await, even for sync-native SDKs.

        Raises:
            UnknownWorkflowError: If `workflow` doesn't exist in `compiled`.
        """

    # -- Optional capability-gated methods (default: not implemented) --

    async def stream(
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AsyncIterator[Any]:
        raise NotImplementedError(f"{self.name} does not declare Capability.STREAMING")

    def supported_patterns(self) -> list[str]:
        """Pattern/topology vocabulary this adapter understands, for
        `validator.py`'s optional pattern-existence check. Adapters
        without a fixed pattern vocabulary (e.g. a loop-based adapter)
        return an empty list — validator treats that as "no constraint",
        not an error."""
        return []

    def export(self, compiled: CompiledArtifact) -> Any:
        """Export a compiled artifact back toward a portable form.

        Only meaningful if `Capability.ROUND_TRIP` is declared. Default
        raises — adapters that support round-tripping (e.g. a future
        Agent Spec bridge) override this.
        """
        raise NotImplementedError(f"{self.name} does not declare Capability.ROUND_TRIP")


def accepted_observation_arguments(adapter: RuntimeAdapter) -> frozenset[str]:
    """Which of the reserved `run()` keyword arguments this adapter accepts.

    Adapters written before observation existed may take no ``**kwargs``;
    passing them an unknown keyword would raise `TypeError`.
    """
    try:
        parameters = inspect.signature(adapter.run).parameters
    except (TypeError, ValueError):
        return frozenset()
    reserved = {EVENT_SINK_KWARG, EXECUTION_CONTEXT_KWARG}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return frozenset(reserved)
    return frozenset(
        name
        for name in reserved
        if name in parameters
        and parameters[name].kind
        in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )


async def call_run(
    adapter: RuntimeAdapter,
    compiled: CompiledArtifact,
    workflow: str,
    input_: str,
    *,
    event_sink: AdapterEventSink | None = None,
    context: AdapterExecutionContext | None = None,
    **kwargs: Any,
) -> AdapterResult:
    """Run a workflow, passing observation arguments only where they are accepted.

    An adapter whose `run()` takes no ``**kwargs`` is called without them and
    simply cannot be observed this way. Use `accepted_observation_arguments`
    to tell the two cases apart.
    """
    accepted = accepted_observation_arguments(adapter)
    if event_sink is not None and EVENT_SINK_KWARG in accepted:
        kwargs[EVENT_SINK_KWARG] = event_sink
    if context is not None and EXECUTION_CONTEXT_KWARG in accepted:
        kwargs[EXECUTION_CONTEXT_KWARG] = context
    return await adapter.run(compiled, workflow, input_, **kwargs)


class AdapterRegistry:
    """Discovers adapters via Python entry points.

    Core never imports any adapter package directly — third parties can
    ship a backend without touching this repo at all by registering an
    entry point in the ``pyagent_blueprint.adapters`` group.
    """

    GROUP = "pyagent_blueprint.adapters"

    @staticmethod
    def discover() -> dict[str, type[RuntimeAdapter]]:
        """Return all installed adapters, keyed by entry-point name.

        An entry point that fails to import (e.g. an adapter registered
        by `pyproject.toml` whose own optional dependency — like
        `pyagent-patterns` for the `pyagent` adapter — isn't installed)
        is skipped rather than raised: one adapter's missing dependency
        must never break discovery of every OTHER adapter. This is what
        lets `validate`/`generate` degrade gracefully with zero runtime
        packages installed, while the zero-dependency reference adapters
        remain fully discoverable.
        """
        import logging
        from importlib.metadata import entry_points

        logger = logging.getLogger(__name__)

        found: dict[str, type[RuntimeAdapter]] = {}
        try:
            eps = entry_points(group=AdapterRegistry.GROUP)
        except TypeError:  # pragma: no cover - py<3.10 signature fallback
            eps = entry_points().get(AdapterRegistry.GROUP, [])  # type: ignore[attr-defined]
        for ep in eps:
            try:
                found[ep.name] = ep.load()
            except ImportError as exc:
                logger.debug(
                    "Adapter '%s' could not be loaded (missing dependency?): %s", ep.name, exc
                )
                continue
        return found

    @staticmethod
    def get(name: str) -> type[RuntimeAdapter]:
        """Look up a single adapter class by entry-point name.

        Raises:
            KeyError: If no adapter is registered under `name`.
        """
        adapters = AdapterRegistry.discover()
        if name not in adapters:
            raise KeyError(f"No adapter registered as '{name}'. Installed: {sorted(adapters)}")
        return adapters[name]
