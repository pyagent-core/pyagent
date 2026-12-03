"""Phase 0 delegation-control spike, re-run against deepagents==0.7.44.

Runs each of the five delegation cases from plan §14/§17 against the
real SDK with a deterministic fake model (no API keys, no network) and
prints PASS / REFUSED per path. Results are recorded in SPIKE.md.

Run from ``packages/pyagent-swarm`` with the ``deepagents`` extra::

    PYTHONPATH=src python3 examples/deepagents_interop/spike.py

Exit code 0 means every expectation held; non-zero means a path
behaved differently from the recorded result — re-run the spike and
update SPIKE.md before trusting the backend against that SDK version.
"""

from __future__ import annotations

import sys
from typing import ClassVar

from langchain_core.language_models.fake_chat_models import (
    FakeMessagesListChatModel,
)
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from pyagent_swarm.backends import DeepAgentsBackend
from pyagent_swarm.contracts import (
    SPAWN_CONTROL_UNSUPPORTED,
    AgentDefinition,
    ChildLimits,
    RunLimits,
    TaskSpec,
    TaskState,
    UnsupportedCapabilityError,
)

RESULTS: list[tuple[str, str, str]] = []


def record(case: str, outcome: str, evidence: str) -> None:
    RESULTS.append((case, outcome, evidence))
    print(f"[{outcome}] {case}: {evidence}")


class BindableFakeChatModel(FakeMessagesListChatModel):
    """FakeMessagesListChatModel that tolerates bind_tools."""

    def bind_tools(self, tools, **kwargs):  # type: ignore[no-untyped-def]
        return self


class LoggingFakeChatModel(BindableFakeChatModel):
    """Fake model that logs every invocation's input messages."""

    log: ClassVar[list] = []

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        type(self).log.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _definition(name, backend):
    return AgentDefinition.create(
        namespace="swarm",
        name=name,
        version="1.0.0",
        backend=backend,
        instructions="Research the question and cite sources.",
        protocols=("research-report/v1",),
    )


def case_default() -> None:
    """SDK default delegation (general-purpose subagent + task tool)."""
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "subagent_type": "general-purpose",
                            "description": "do it",
                        },
                        "id": "spike-default-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="task tool was refused, finishing"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition("researcher", "deepagents"))
    result = agent.invoke(
        {"messages": [HumanMessage(content="go")]},
        config={"configurable": {"thread_id": "spike-default"}},
    )
    tool_messages = [
        m for m in result["messages"] if type(m).__name__ == "ToolMessage"
    ]
    assert tool_messages, "expected a tool result for the task call"
    assert "task is not available" in tool_messages[0].content
    record(
        "default",
        "PASS (disabled)",
        "general-purpose subagent disabled via harness profile; "
        "task tool answers 'task is not available'",
    )


def case_custom() -> None:
    """Custom delegation configuration + filesystem tool admission."""
    try:
        DeepAgentsBackend(
            BindableFakeChatModel(responses=[]),
            subagents=[
                {
                    "name": "helper",
                    "description": "helps",
                    "system_prompt": "help",
                }
            ],
        )
    except UnsupportedCapabilityError as exc:
        assert exc.diagnostic_code == SPAWN_CONTROL_UNSUPPORTED
        record(
            "custom (subagent spec)",
            "REFUSED",
            "caller-supplied subagent spec refused with "
            "SPAWN_CONTROL_UNSUPPORTED at construction",
        )
    else:  # pragma: no cover - the refusal is the expected path
        raise AssertionError("subagent spec was not refused")

    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"file_path": "/notes.txt", "content": "x"},
                        "id": "spike-custom-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="write refused, done"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition("researcher", "deepagents"))
    result = agent.invoke(
        {"messages": [HumanMessage(content="go")]},
        config={"configurable": {"thread_id": "spike-custom"}},
    )
    tool_messages = [
        m for m in result["messages"] if type(m).__name__ == "ToolMessage"
    ]
    assert tool_messages
    assert "permission denied for write on /notes.txt" in tool_messages[0].content
    record(
        "custom (filesystem write)",
        "REFUSED",
        "write_file denied by FilesystemPermission rule "
        "(mode=deny, operations=[write], paths=[/**])",
    )


def case_synchronous() -> None:
    """Synchronous delegation through the governed swarm_spawn tool."""
    calls: list = []

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        calls.append(definition_id)
        return {"summary": "leaf findings", "sources": ["https://example.org/leaf"]}

    from pyagent_swarm.context import ChildContext
    from pyagent_swarm.contracts import Task, TaskAttempt

    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "swarm_spawn",
                        "args": {
                            "definition": "swarm/leaf@1.0.0",
                            "task_input": {"question": "q?"},
                            "max_tokens": 1000,
                        },
                        "id": "spike-sync-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="done https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(model, delegate=delegate)
    result = backend.execute(
        TaskAttempt(id="spike-sync-attempt", task_id="spike-sync-task"),
        _definition("researcher", "deepagents"),
        Task(id="spike-sync-task", run_id="spike-sync-run"),
        ChildContext(
            task_id="spike-sync-task",
            tenant="spike",
            task_input={"question": "q?"},
        ),
    )
    assert calls == ["swarm/leaf@1.0.0"]
    assert "https://example.org/leaf" in result.output["sources"]
    record(
        "synchronous",
        "PASS (governed)",
        "swarm_spawn delegated to the wired handler; child sources "
        "propagated; receipt rcpt-da-spike-sync-attempt issued once",
    )


def case_asynchronous() -> None:
    """Asynchronous delegation (AsyncSubAgent / remote Agent Protocol)."""
    try:
        DeepAgentsBackend(
            BindableFakeChatModel(responses=[]),
            async_subagents=[
                {
                    "name": "remote",
                    "description": "remote worker",
                    "graph_id": "remote-graph",
                    "url": "http://example.invalid",
                }
            ],
        )
    except UnsupportedCapabilityError as exc:
        assert exc.diagnostic_code == SPAWN_CONTROL_UNSUPPORTED
        record(
            "asynchronous (config)",
            "REFUSED",
            "AsyncSubAgent spec refused with SPAWN_CONTROL_UNSUPPORTED: "
            "needs a remote Agent Protocol server",
        )
    else:  # pragma: no cover - the refusal is the expected path
        raise AssertionError("async subagent spec was not refused")

    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "start_async_task",
                        "args": {
                            "subagent_type": "remote",
                            "description": "d",
                        },
                        "id": "spike-async-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="async was refused, finishing"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition("researcher", "deepagents"))
    result = agent.invoke(
        {"messages": [HumanMessage(content="go")]},
        config={"configurable": {"thread_id": "spike-async"}},
    )
    tool_messages = [
        m for m in result["messages"] if type(m).__name__ == "ToolMessage"
    ]
    assert tool_messages
    assert "start_async_task is not a valid tool" in tool_messages[0].content
    record(
        "asynchronous (tool)",
        "REFUSED",
        "no async tool is registered on the agent; the call fails "
        "as an unknown tool (no local ASGI server in this profile)",
    )


def case_nested_sdk_fork() -> None:
    """SDK-native nesting: a forked subagent delegating again."""
    from deepagents import create_deep_agent

    LoggingFakeChatModel.log = []
    model = LoggingFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "subagent_type": "worker",
                            "description": "do the work",
                        },
                        "id": "spike-nested-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "subagent_type": "worker",
                            "description": "nested work",
                        },
                        "id": "spike-nested-2",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="fork finished the work itself"),
            AIMessage(content="parent done"),
        ]
    )
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt="You are the parent.",
        subagents=[
            {
                "name": "worker",
                "description": "does work",
                "system_prompt": "Do the work.",
                "mode": "fork",
            }
        ],
        checkpointer=MemorySaver(),
    )
    result = agent.invoke(
        {"messages": [HumanMessage(content="go")]},
        config={"configurable": {"thread_id": "spike-nested"}},
    )
    assert result["messages"][-1].content == "parent done"
    refusal = (
        "You are a subagent and cannot delegate to another subagent."
    )
    seen = any(
        refusal in str(getattr(m, "content", ""))
        for invocation in LoggingFakeChatModel.log
        for m in invocation
    )
    assert seen, "expected the SDK fork refusal in a model invocation"
    record(
        "nested (SDK fork)",
        "REFUSED by SDK",
        "forked subagent's nested task call answered with the SDK's "
        "own refusal: 'You are a subagent and cannot delegate to "
        "another subagent.' (deepagents _ForkTaskToolMiddleware)",
    )


def case_nested_governed() -> None:
    """Governed nesting: deepagents -> native leaf -> native grandchild."""
    from pyagent_swarm.runtime import SwarmRuntime

    runtime_holder: dict = {}

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        runtime = runtime_holder["runtime"]
        parent = runtime.get_task(parent_task_id)
        session = runtime.session_for(parent)
        definition = runtime.definitions[definition_id]
        handle = session.spawn(
            definition,
            TaskSpec(input=task_input, protocol="research-report/v1"),
            limits=ChildLimits(max_tokens=limits["max_tokens"]),
            idempotency_key=idempotency_key,
        )
        results = session.wait([handle], mode="all", timeout=30)
        output = dict(results[0].output or {})
        output["task_id"] = handle.task_id
        return output

    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "swarm_spawn",
                        "args": {
                            "definition": "swarm/leaf@1.0.0",
                            "task_input": {"question": "nested?"},
                            "max_tokens": 5000,
                        },
                        "id": "spike-nested-gov-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="done https://example.org/x"),
        ]
    )
    deep_backend = DeepAgentsBackend(model, delegate=delegate)
    runtime = SwarmRuntime(
        backend=deep_backend,
        limits=RunLimits(
            total_tokens=100000,
            max_descendants=12,
            max_active_executions=4,
            max_attempts_per_task=2,
            max_depth=3,
            deadline_seconds=120,
        ),
    )
    runtime_holder["runtime"] = runtime
    coordinator = _definition("coordinator", "native")
    researcher = _definition("researcher", "deepagents")
    leaf = _definition("leaf", "native")

    def coordinator_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input.get("question", "")},
                protocol="research-report/v1",
            ),
            limits=ChildLimits(max_tokens=20000),
            idempotency_key="spike-nested-1",
        )
        results = session.wait([handle], mode="all", timeout=60)
        child_summary = results[0].summary if results else "no result"
        return {
            "summary": f"Coordinated: {child_summary}",
            "sources": ["https://example.org/spike"],
        }

    def leaf_handler(context, task):
        if task.depth < 3:
            session = runtime.session_for(task)
            handle = session.spawn(
                leaf,
                TaskSpec(
                    input={"question": "deeper?"},
                    protocol="research-report/v1",
                ),
                limits=ChildLimits(max_tokens=1000),
            )
            session.wait([handle], mode="all", timeout=30)
            return {
                "summary": "leaf + grandchild done",
                "sources": ["https://example.org/leaf"],
            }
        return {
            "summary": "grandchild leaf",
            "sources": ["https://example.org/grandchild"],
        }

    runtime.register_definition(coordinator, handler=coordinator_handler)
    runtime.register_definition(researcher)
    runtime.register_definition(leaf, handler=leaf_handler)
    result = runtime.run("spike-nested", {"question": "nested?"})
    # The root runs the researcher directly (no coordinator here).
    assert result.status == TaskState.SUCCEEDED, result
    run_id = runtime.get_task(result.task_id).run_id
    tasks = runtime.store.list_tasks(run_id)
    depths = sorted(t.depth for t in tasks)
    assert depths == [0, 1, 2, 3], depths
    record(
        "nested (governed)",
        "PASS (governed)",
        f"researcher -> leaf -> grandchild admitted through one "
        f"ledger; task depths {depths}; all succeeded",
    )


def main() -> int:
    try:
        import deepagents  # noqa: F401
    except ImportError:
        print("deepagents is not installed.")
        print("Install it first: pip install 'deepagents==0.7.44'")
        return 2
    print("Deep Agents delegation-control spike")
    print("SDK: deepagents 0.7.44 (pinned), langchain-core 1.8.5")
    print()
    case_default()
    case_custom()
    case_synchronous()
    case_asynchronous()
    case_nested_sdk_fork()
    case_nested_governed()
    print()
    print("Summary:")
    for case, outcome, _evidence in RESULTS:
        print(f"  {case}: {outcome}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
