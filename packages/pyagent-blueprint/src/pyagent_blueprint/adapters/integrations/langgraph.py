"""LangGraphAdapter: a real (not stubbed) pyagent-blueprint RuntimeAdapter
targeting LangGraph's `StateGraph`.

Ships inside `pyagent-blueprint` behind the optional `langgraph` extra
(`pip install "pyagent-blueprint[langgraph]"`) rather than as a separate
package — only importable when `langgraph` itself is installed, and
`AdapterRegistry.discover()` skips it gracefully otherwise. Certified
against the shared `AdapterConformanceSuite`, the same acceptance bar a
third-party adapter author would have to pass.

Node bodies use a deterministic mock LLM call (no API key required) so
this adapter is fully testable without network access — the point is to
prove the `RuntimeAdapter` contract maps cleanly onto LangGraph's actual
graph-execution engine (nodes, edges, compiled `Runnable`, `.ainvoke`,
`.astream`), not to be a production LLM integration.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from pyagent_blueprint.adapter import (
    AdapterEventType,
    AdapterResult,
    Capability,
    CompiledArtifact,
    EventEmitter,
    RuntimeAdapter,
    ScriptedResponses,
    UnknownWorkflowError,
    get_event_sink,
    get_execution_context,
)
from pyagent_blueprint.adapters.reference._common import (
    diagnose_common_governance,
    flatten_agent_refs,
    mock_call,
)

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

    from pyagent_blueprint.ir import BlueprintIR

# Where a run's observation travels: LangGraph hands `config` to every node, and
# runs nodes in worker threads, so a context variable would not be a safe carrier.
_RUN_KEY = "pyagent_blueprint_run"


class _RunObservation:
    """What the nodes of one `run()` report to, and answer from."""

    def __init__(self, events: EventEmitter, script: ScriptedResponses | None) -> None:
        self.events = events
        self.script = script


class _GraphState(TypedDict):
    input: str
    output: str
    trace: list[str]


class LangGraphHandle:
    """Opaque compiled artifact: workflow name -> compiled LangGraph app."""

    def __init__(
        self, apps: dict[str, Any], agents: dict[str, tuple[str, ...]] | None = None
    ) -> None:
        self.apps = apps
        self.agents = agents or {}


def _make_node(agent_name: str, prompt: str):
    def _node(state: _GraphState, config: RunnableConfig) -> _GraphState:
        run: _RunObservation | None = config.get("configurable", {}).get(_RUN_KEY)
        if run is not None:
            run.events.emit(AdapterEventType.AGENT_STARTED, agent_name)
        try:
            if run is not None and run.script is not None:
                result = run.script.next()
            else:
                result = mock_call(agent_name, prompt, state["output"] or state["input"])
        except Exception as exc:
            if run is not None:
                run.events.emit(AdapterEventType.AGENT_FAILED, agent_name, error=type(exc).__name__)
            raise
        if run is not None:
            run.events.emit(AdapterEventType.AGENT_COMPLETED, agent_name)
        return {
            "input": state["input"],
            "output": result,
            "trace": [*state["trace"], agent_name],
        }

    return _node


class LangGraphAdapter(RuntimeAdapter):
    """Compiles each blueprint workflow into a real LangGraph `StateGraph`.

    Every agent referenced by a workflow becomes a node in a linear chain
    (agent-ref order, resolved via `flatten_agent_refs`) wired
    START -> agent_1 -> agent_2 -> ... -> END. This mirrors
    `SequentialChainAdapter`'s topology exactly but through LangGraph's
    real graph-compilation and execution engine, which is what makes this
    a meaningful proof point rather than a restatement of the reference
    adapter.
    """

    name = "langgraph"
    capabilities = Capability.STREAMING | Capability.RUNTIME_EVENTS | Capability.SCRIPTED_MODEL

    def compile(self, ir: BlueprintIR) -> CompiledArtifact:
        diagnostics = diagnose_common_governance(ir)
        intent: dict[str, str] = {}
        apps: dict[str, Any] = {}
        agents: dict[str, tuple[str, ...]] = {}

        for wf_name, wf in ir.workflows.items():
            intent[wf_name] = wf.pattern
            refs = flatten_agent_refs(wf.agents)
            agents[wf_name] = tuple(refs)

            graph = StateGraph(_GraphState)
            prev_node_name = START
            for agent_name in refs:
                agent_ir = ir.agents.get(agent_name)
                prompt = agent_ir.prompt if agent_ir else ""
                graph.add_node(agent_name, _make_node(agent_name, prompt))
                graph.add_edge(prev_node_name, agent_name)
                prev_node_name = agent_name
            graph.add_edge(prev_node_name, END)

            apps[wf_name] = graph.compile()

        return CompiledArtifact(
            handle=LangGraphHandle(apps, agents), diagnostics=diagnostics, intent=intent
        )

    async def run(
        self, artifact: CompiledArtifact, workflow: str, input_: str, **kwargs: Any
    ) -> AdapterResult:
        handle: LangGraphHandle = artifact.handle
        app = handle.apps.get(workflow)
        if app is None:
            raise UnknownWorkflowError(f"Unknown workflow: {workflow!r}")

        events = EventEmitter(get_event_sink(kwargs), workflow)
        context = get_execution_context(kwargs)
        observation = _RunObservation(events, context.scripted_responses() if context else None)
        config: RunnableConfig = {"configurable": {_RUN_KEY: observation}}

        events.emit(
            AdapterEventType.WORKFLOW_STARTED,
            pattern=artifact.intent.get(workflow, ""),
            agents=list(handle.agents.get(workflow, ())),
        )
        try:
            final_state: _GraphState = await app.ainvoke(
                {"input": input_, "output": "", "trace": []}, config
            )
        except Exception as exc:
            events.emit(AdapterEventType.WORKFLOW_FAILED, error=type(exc).__name__)
            raise
        events.emit(AdapterEventType.WORKFLOW_COMPLETED)
        return AdapterResult(
            output=final_state["output"],
            raw=final_state,
            usage={"nodes_executed": len(final_state["trace"])},
        )

    async def stream(self, artifact: CompiledArtifact, workflow: str, input_: str, **kwargs: Any):
        handle: LangGraphHandle = artifact.handle
        app = handle.apps.get(workflow)
        if app is None:
            raise UnknownWorkflowError(f"Unknown workflow: {workflow!r}")

        async for event in app.astream({"input": input_, "output": "", "trace": []}):
            for node_name, node_state in event.items():
                yield f"[{node_name}] {node_state['output']}"
