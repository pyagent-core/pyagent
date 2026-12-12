"""The optional observation boundary: events, scripted models, `call_run`."""

from __future__ import annotations

from typing import Any

import pytest
from pyagent_blueprint import (
    AdapterEvent,
    AdapterEventType,
    AdapterExecutionContext,
    AdapterResult,
    Capability,
    CompiledArtifact,
    EventEmitter,
    RuntimeAdapter,
    ScriptedResponses,
    ScriptExhaustedError,
    accepted_observation_arguments,
    call_run,
    get_event_sink,
    get_execution_context,
)
from pyagent_blueprint.adapter import EVENT_SINK_KWARG, EXECUTION_CONTEXT_KWARG
from pyagent_blueprint.adapters.reference.single_agent import SingleAgentAdapter
from pyagent_blueprint.conformance import (
    CANONICAL_FIXTURES,
    AdapterConformanceSuite,
    CollectingEventSink,
    validate_event_sequence,
)


class _Adapter(RuntimeAdapter):
    """Records the keyword arguments `run()` actually received."""

    name = "recording"
    capabilities = Capability.NONE

    def __init__(self) -> None:
        self.received: dict[str, Any] = {}

    def compile(self, ir: Any) -> CompiledArtifact:
        return CompiledArtifact(handle=object())

    async def run(
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        self.received = kwargs
        return AdapterResult(output="ok")


class _LegacyAdapter(_Adapter):
    """Written before observation existed: no ``**kwargs`` at all."""

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str
    ) -> AdapterResult:
        return AdapterResult(output="legacy")


class _KeywordOnlyAdapter(_Adapter):
    async def run(  # type: ignore[override]
        self,
        compiled: CompiledArtifact,
        workflow: str,
        input_: str,
        *,
        pyagent_event_sink: Any = None,
    ) -> AdapterResult:
        self.received = {EVENT_SINK_KWARG: pyagent_event_sink}
        return AdapterResult(output="kw")


def _event(kind: str, agent: str = "", sequence: int | None = None, wf: str = "main") -> Any:
    return AdapterEvent(event_type=kind, sequence=sequence, agent_name=agent, workflow_name=wf)


def test_existing_capability_values_are_unchanged() -> None:
    assert [c.value for c in (Capability.STREAMING, Capability.NATIVE_TOOL_CALLING)] == [1, 2]
    assert Capability.ROUND_TRIP.value == 16
    assert Capability.RUNTIME_EVENTS.value == 32
    assert Capability.SCRIPTED_MODEL.value == 64


def test_get_event_sink_and_context() -> None:
    sink = CollectingEventSink()
    context = AdapterExecutionContext(seed=3)
    assert get_event_sink({}) is None
    assert get_event_sink({EVENT_SINK_KWARG: sink}) is sink
    assert get_execution_context({}) is None
    assert get_execution_context({EXECUTION_CONTEXT_KWARG: context}) is context
    with pytest.raises(TypeError, match="emit"):
        get_event_sink({EVENT_SINK_KWARG: object()})
    with pytest.raises(TypeError, match="AdapterExecutionContext"):
        get_execution_context({EXECUTION_CONTEXT_KWARG: {"seed": 1}})


def test_emitter_numbers_events_and_is_silent_without_a_sink() -> None:
    sink = CollectingEventSink()
    emitter = EventEmitter(sink, "main")
    emitter.emit(AdapterEventType.WORKFLOW_STARTED, pattern="pipeline")
    emitter.emit("native.thing", "writer", tokens=3)
    assert [(e.sequence, e.event_type, e.workflow_name) for e in sink.events] == [
        (0, "workflow.started", "main"),
        (1, "native.thing", "main"),
    ]
    assert sink.events[1].agent_name == "writer"
    assert sink.events[1].payload == {"tokens": 3}
    EventEmitter(None, "main").emit(AdapterEventType.WORKFLOW_STARTED)  # no error


def test_a_failing_sink_propagates() -> None:
    class Failing:
        def emit(self, event: AdapterEvent) -> None:
            raise RuntimeError("sink down")

    with pytest.raises(RuntimeError, match="sink down"):
        EventEmitter(Failing(), "main").emit(AdapterEventType.WORKFLOW_STARTED)


def test_scripted_responses_in_order_then_exhausted() -> None:
    script = ScriptedResponses(["a", "b"])
    assert (script.next(), script.next(), script.calls) == ("a", "b", 2)
    with pytest.raises(ScriptExhaustedError, match="2 response"):
        script.next()
    assert script.calls == 2


def test_scripted_responses_can_repeat_the_last() -> None:
    script = ScriptedResponses(["a", "b"], repeat_last=True)
    assert [script.next() for _ in range(4)] == ["a", "b", "b", "b"]
    with pytest.raises(ScriptExhaustedError):
        ScriptedResponses([], repeat_last=True).next()


def test_context_hands_out_independent_cursors() -> None:
    context = AdapterExecutionContext(model_script=("only",))
    first, second = context.scripted_responses(), context.scripted_responses()
    assert first is not None and second is not None
    assert first.next() == second.next() == "only"
    assert AdapterExecutionContext().scripted_responses() is None


@pytest.mark.parametrize(
    ("adapter", "expected"),
    [
        (_Adapter(), {EVENT_SINK_KWARG, EXECUTION_CONTEXT_KWARG}),
        (_LegacyAdapter(), set()),
        (_KeywordOnlyAdapter(), {EVENT_SINK_KWARG}),
    ],
    ids=["kwargs", "legacy", "keyword-only"],
)
def test_accepted_observation_arguments(adapter: RuntimeAdapter, expected: set[str]) -> None:
    assert accepted_observation_arguments(adapter) == expected


async def test_call_run_passes_only_what_is_accepted() -> None:
    sink, context = CollectingEventSink(), AdapterExecutionContext(seed=1)
    compiled = CompiledArtifact(handle=None)

    full = _Adapter()
    await call_run(full, compiled, "main", "hi", event_sink=sink, context=context, extra=1)
    assert full.received == {
        EVENT_SINK_KWARG: sink,
        EXECUTION_CONTEXT_KWARG: context,
        "extra": 1,
    }

    bare = _Adapter()
    await call_run(bare, compiled, "main", "hi")
    assert bare.received == {}

    legacy = await call_run(_LegacyAdapter(), compiled, "main", "hi", event_sink=sink)
    assert legacy.output == "legacy"

    keyword_only = _KeywordOnlyAdapter()
    await call_run(keyword_only, compiled, "main", "hi", event_sink=sink, context=context)
    assert keyword_only.received == {EVENT_SINK_KWARG: sink}


GOOD = [
    _event("workflow.started", sequence=0),
    _event("agent.started", "a", 1),
    _event("agent.completed", "a", 2),
    _event("workflow.completed", sequence=3),
]


def test_valid_sequences() -> None:
    assert validate_event_sequence(GOOD) == []
    failed = [GOOD[0], GOOD[1], _event("agent.failed", "a", 2), _event("workflow.failed", "", 3)]
    assert validate_event_sequence(failed) == []
    unnumbered = [_event(e.event_type, e.agent_name) for e in GOOD]
    assert validate_event_sequence(unnumbered) == []
    native = [GOOD[0], _event("vendor.native", sequence=1), *GOOD[1:]]
    assert validate_event_sequence(native[:1] + native[1:2] + _renumber(GOOD[1:], 2)) == []


def _renumber(events: list[Any], start: int) -> list[Any]:
    return [_event(e.event_type, e.agent_name, start + i) for i, e in enumerate(events)]


@pytest.mark.parametrize(
    ("events", "problem"),
    [
        ([], "no events"),
        (GOOD[1:], "first event"),
        (GOOD[:-1], "no terminal"),
        ([*GOOD, _event("agent.started", "b", 4)], "follow the terminal"),
        ([*GOOD[:3], GOOD[3], _event("workflow.failed", "", 4)], "more than one terminal"),
        ([GOOD[0], GOOD[0], *GOOD[1:]], "more than one 'workflow.started'"),
        ([GOOD[0], GOOD[1], GOOD[1], GOOD[2], GOOD[3]], "started twice"),
        ([GOOD[0], _event("agent.completed", "ghost", 1), GOOD[3]], "without starting"),
        ([GOOD[0], GOOD[1], GOOD[3]], "never finished"),
        ([GOOD[0], GOOD[2], GOOD[1], GOOD[3]], "sequence numbers"),
        ([GOOD[0], _event("agent.started", "a"), GOOD[2], GOOD[3]], "some events"),
        (
            [GOOD[0], _event("agent.started", "a", 1, wf="other"), *GOOD[2:]],
            "more than one workflow",
        ),
    ],
)
def test_broken_sequences_are_reported(events: list[Any], problem: str) -> None:
    assert any(problem in found for found in validate_event_sequence(events))


async def test_single_agent_reports_what_it_ran() -> None:
    adapter = SingleAgentAdapter()
    compiled = adapter.compile(CANONICAL_FIXTURES["single_agent"])
    sink = CollectingEventSink()
    await call_run(adapter, compiled, "main", "hello", event_sink=sink)
    assert [e.event_type for e in sink.events] == [
        "workflow.started",
        "agent.started",
        "agent.completed",
        "workflow.completed",
    ]
    started = sink.events[0]
    assert started.payload == {"pattern": "single", "agents": ["solo"]}
    assert [e.agent_name for e in sink.events] == ["", "solo", "solo", ""]
    assert "hello" not in str([e.payload for e in sink.events])


async def test_single_agent_failure_is_a_terminal_event() -> None:
    adapter = SingleAgentAdapter()
    compiled = adapter.compile(CANONICAL_FIXTURES["single_agent"])
    sink = CollectingEventSink()
    with pytest.raises(ScriptExhaustedError):
        await call_run(
            adapter,
            compiled,
            "main",
            "hello",
            event_sink=sink,
            context=AdapterExecutionContext(model_script=()),
        )
    assert validate_event_sequence(sink.events) == []
    assert sink.events[-1].event_type == "workflow.failed"
    assert sink.events[-1].payload == {"error": "ScriptExhaustedError"}


class _SilentAdapter(SingleAgentAdapter):
    """Claims RUNTIME_EVENTS but emits nothing."""

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        return AdapterResult(output="quiet")


class _DeafAdapter(SingleAgentAdapter):
    """Claims RUNTIME_EVENTS but its run() cannot receive a sink."""

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str
    ) -> AdapterResult:
        return AdapterResult(output="deaf")


class _IgnoresScript(SingleAgentAdapter):
    """Claims SCRIPTED_MODEL but answers from its own model."""

    async def run(  # type: ignore[override]
        self, compiled: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        return AdapterResult(output="own answer")


@pytest.mark.parametrize("adapter_class", [_SilentAdapter, _DeafAdapter])
async def test_suite_rejects_a_false_runtime_events_claim(adapter_class: type) -> None:
    suite = AdapterConformanceSuite()
    with pytest.raises(AssertionError):
        await suite.test_runtime_events_form_valid_sequence_if_declared(
            adapter_class(), "single_agent"
        )


async def test_suite_rejects_a_false_scripted_model_claim() -> None:
    with pytest.raises(AssertionError):
        await AdapterConformanceSuite().test_scripted_model_if_declared(_IgnoresScript())


async def test_suite_skips_what_is_not_declared() -> None:
    suite = AdapterConformanceSuite()
    with pytest.raises(pytest.skip.Exception):
        await suite.test_runtime_events_form_valid_sequence_if_declared(_Adapter(), "single_agent")
    with pytest.raises(pytest.skip.Exception):
        await suite.test_scripted_model_if_declared(_Adapter())


def test_langgraph_adapter_accepts_observation_arguments() -> None:
    pytest.importorskip("langgraph")
    from pyagent_blueprint.adapters.integrations.langgraph import LangGraphAdapter

    assert accepted_observation_arguments(LangGraphAdapter()) == {
        EVENT_SINK_KWARG,
        EXECUTION_CONTEXT_KWARG,
    }
