"""Native -> Deep Agents -> native interop example (plan §14, §17 Phase 4).

Runs the §16.1-style recursive research workflow with mixed backends
under one run ledger — no API keys, no network:

- a native ``coordinator`` spawns a Deep Agents ``researcher``;
- the researcher's model delegates through the governed ``swarm_spawn``
  tool to a native ``leaf`` researcher;
- the leaf's result flows back through the Deep Agents agent, and the
  coordinator combines everything.

The delegate wires ``swarm_spawn`` to ``SwarmSession.spawn`` + ``wait``,
so the child spawned through the Deep Agents backend goes through the
same admission path (depth, descendants, permissions, ledger) as a
native child. Run it from ``packages/pyagent-swarm`` with the
``deepagents`` extra installed::

    PYTHONPATH=src python3 examples/deepagents_interop/run_example.py
"""

from __future__ import annotations

import sys

from langchain_core.language_models.fake_chat_models import (
    FakeMessagesListChatModel,
)
from langchain_core.messages import AIMessage

from pyagent_swarm.backends import DeepAgentsBackend
from pyagent_swarm.contracts import (
    ChildLimits,
    RunLimits,
    TaskSpec,
    TaskState,
)
from pyagent_swarm.runtime import SwarmRuntime


class BindableFakeChatModel(FakeMessagesListChatModel):
    """FakeMessagesListChatModel that tolerates bind_tools.

    The stock fake raises ``NotImplementedError`` from ``bind_tools``,
    which the Deep Agents harness calls on every model step. Canned
    replies already carry their tool calls, so binding returns the
    model unchanged. (Also used by ``tests/test_deepagents.py``.)
    """

    def bind_tools(self, tools, **kwargs):  # type: ignore[no-untyped-def]
        return self


def main() -> int:
    if not DeepAgentsBackend.check()["installed"]:
        print("deepagents is not installed.")
        print("Install it first: pip install 'deepagents==0.7.44'")
        return 2

    runtime_holder: dict = {}
    events: list[tuple] = []

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        """Turn a ``swarm_spawn`` call into an admitted Swarm child."""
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

    # The researcher's scripted model: delegate once, then report.
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "swarm_spawn",
                        "args": {
                            "definition": "swarm/leaf@1.0.0",
                            "task_input": {
                                "question": "Compare approaches to recursive delegation."
                            },
                            "max_tokens": 5000,
                        },
                        "id": "call-example-leaf-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "Deep research complete: recursive delegation bounds "
                    "cost by admitting every descendant through one "
                    "ledger. See "
                    "https://example.org/deepagents-interop for "
                    "the comparison."
                )
            ),
        ]
    )
    deep_backend = DeepAgentsBackend(
        model,
        delegate=delegate,
        on_event=lambda t, r, task_id, p: events.append((t, r, task_id, p)),
    )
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

    from pyagent_swarm.contracts import AgentDefinition

    coordinator = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Coordinate the research.",
        protocols=("research-report/v1",),
    )
    researcher = AgentDefinition.create(
        namespace="swarm",
        name="researcher",
        version="1.0.0",
        backend="deepagents",
        instructions="Research the question and cite sources.",
        protocols=("research-report/v1",),
    )
    leaf = AgentDefinition.create(
        namespace="swarm",
        name="leaf",
        version="1.0.0",
        backend="native",
        instructions="Research the question and cite sources.",
        protocols=("research-report/v1",),
    )

    def leaf_handler(context, task):
        return {
            "summary": (
                "Leaf research on: "
                f"{context.task_input.get('question', '')}"
            ),
            "sources": ["https://example.org/leaf"],
        }

    def coordinator_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input.get("question", "")},
                protocol="research-report/v1",
            ),
            limits=ChildLimits(max_tokens=20000),
            idempotency_key="interop-example-1",
        )
        results = session.wait([handle], mode="all", timeout=60)
        child_summary = results[0].summary if results else "no result"
        return {
            "summary": f"Coordinated research: {child_summary}",
            "sources": ["https://example.org/interop"],
        }

    runtime.register_definition(coordinator, handler=coordinator_handler)
    runtime.register_definition(researcher)
    runtime.register_definition(leaf, handler=leaf_handler)

    result = runtime.run(
        "interop",
        {"question": "Compare approaches to recursive delegation."},
    )
    print(f"run status: {result.status.value}")
    print(f"summary: {result.summary}")
    print()
    print("task tree:")
    print(runtime.task_tree_text(runtime.get_task(result.task_id).run_id))
    print()
    run_id = runtime.get_task(result.task_id).run_id
    ledger = runtime._ledgers[run_id]
    ledger.check_invariant()
    print(
        f"ledger: settled {ledger.total_tokens()} tokens, "
        f"{ledger.count_descendants()} descendants, invariant holds"
    )
    deep_events = [
        e for e in events if e[0].startswith("swarm.backend.deepagents.")
    ]
    print(f"deep-agents backend events: {len(deep_events)}")
    for event_type, _run_id, task_id, payload in deep_events:
        if event_type.endswith((".delegated", ".usage", ".completed")):
            print(f"  {event_type} task={task_id} {payload}")
    return 0 if result.status == TaskState.SUCCEEDED else 1


if __name__ == "__main__":
    sys.exit(main())
