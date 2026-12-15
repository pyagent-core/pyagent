"""Event emission and scripted models for the PyAgent and LangGraph adapters."""

from __future__ import annotations

from typing import Any

import pytest
from pyagent_blueprint.adapter import (
    AdapterEventType,
    AdapterExecutionContext,
    ScriptExhaustedError,
    call_run,
)
from pyagent_blueprint.adapters.pyagent_adapter import PyAgentAdapter
from pyagent_blueprint.conformance import CollectingEventSink, validate_event_sequence
from pyagent_blueprint.ir import BlueprintIR
from pyagent_blueprint.loader import load_blueprint_from_str

PIPELINE = """
api_version: pyagent/v1
metadata: {name: p, version: 0.1.0}
providers: {primary: {model: mock}}
agents:
  first: {prompt: "one", provider: primary}
  second: {prompt: "two", provider: primary}
workflows:
  main:
    pattern: pipeline
    agents:
      stages: {first: first, second: second}
"""
FAN_OUT = """
api_version: pyagent/v1
metadata: {name: f, version: 0.1.0}
providers: {primary: {model: mock}}
agents:
  a1: {prompt: "one", provider: primary}
  a2: {prompt: "two", provider: primary}
  agg: {prompt: "merge", provider: primary}
workflows:
  main:
    pattern: fan_out_fan_in
    agents:
      agents: [a1, a2]
      aggregator: agg
"""


def adapters() -> list[Any]:
    found: list[Any] = [PyAgentAdapter()]
    try:
        from pyagent_blueprint.adapters.integrations.langgraph import LangGraphAdapter
    except ImportError:
        return found
    return [*found, LangGraphAdapter()]


@pytest.fixture(params=adapters(), ids=lambda a: a.name)
def adapter(request: pytest.FixtureRequest) -> Any:
    return request.param


def compile_(adapter: Any, text: str) -> Any:
    return adapter.compile(BlueprintIR.from_spec(load_blueprint_from_str(text)))


async def events_for(adapter: Any, compiled: Any, **kwargs: Any) -> tuple[Any, CollectingEventSink]:
    sink = CollectingEventSink()
    result = await call_run(adapter, compiled, "main", "task", event_sink=sink, **kwargs)
    return result, sink


async def test_a_pipeline_reports_each_agent_in_order(adapter: Any) -> None:
    _, sink = await events_for(adapter, compile_(adapter, PIPELINE))
    assert validate_event_sequence(sink.events) == []
    assert [(e.event_type, e.agent_name) for e in sink.events] == [
        ("workflow.started", ""),
        ("agent.started", "first"),
        ("agent.completed", "first"),
        ("agent.started", "second"),
        ("agent.completed", "second"),
        ("workflow.completed", ""),
    ]
    started = sink.events[0]
    assert started.payload == {"pattern": "pipeline", "agents": ["first", "second"]}


async def test_each_agent_takes_the_next_scripted_response(adapter: Any) -> None:
    context = AdapterExecutionContext(model_script=("one", "two"))
    compiled = compile_(adapter, PIPELINE)
    for _ in range(2):  # a second run starts from the top of the script again
        result, _ = await events_for(adapter, compiled, context=context)
        assert "two" in str(result.output)


async def test_an_exhausted_script_fails_the_run_and_says_so(adapter: Any) -> None:
    compiled = compile_(adapter, PIPELINE)
    sink = CollectingEventSink()
    with pytest.raises(ScriptExhaustedError):
        await call_run(
            adapter,
            compiled,
            "main",
            "task",
            event_sink=sink,
            context=AdapterExecutionContext(model_script=("only one",)),
        )
    types = [e.event_type for e in sink.events]
    assert types[-2:] == [AdapterEventType.AGENT_FAILED, AdapterEventType.WORKFLOW_FAILED]
    assert validate_event_sequence(sink.events) == []
    assert sink.events[-2].payload == {"error": "ScriptExhaustedError"}


async def test_nothing_is_emitted_without_a_sink(adapter: Any) -> None:
    result = await call_run(adapter, compile_(adapter, PIPELINE), "main", "task")
    assert result.output


async def test_runs_do_not_share_events() -> None:
    adapter = PyAgentAdapter()
    compiled = compile_(adapter, PIPELINE)
    first, second = CollectingEventSink(), CollectingEventSink()
    await call_run(adapter, compiled, "main", "task", event_sink=first)
    await call_run(adapter, compiled, "main", "task", event_sink=second)
    assert len(first.events) == len(second.events) == 6


async def test_parallel_agents_all_report_to_their_own_run() -> None:
    adapter = PyAgentAdapter()
    compiled = compile_(adapter, FAN_OUT)
    _, sink = await events_for(adapter, compiled)
    assert validate_event_sequence(sink.events) == []
    finished = {e.agent_name for e in sink.events if e.event_type == "agent.completed"}
    assert finished == {"a1", "a2", "agg"}
    assert sink.events[0].payload["agents"] == ["a1", "a2", "agg"]
