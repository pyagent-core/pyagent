"""First-increment integration tests (plan §17 Phase 1 acceptance gate).

End-to-end coverage: blueprint -> runtime -> recursive run, concurrent
spawns under a tight budget, and waiting parents that do not block
their children. Stdlib only, no network.
"""

import threading
import time
from pathlib import Path

import pytest

from pyagent_swarm.contracts import (
    BudgetError,
    ChildLimits,
    RunLimits,
    TaskSpec,
    TaskState,
)
from pyagent_swarm.runtime import SwarmRuntime
from pyagent_swarm.spec import compile_spec, default_recursive_research_spec
from pyagent_swarm.storage import InMemoryRunStore

EXAMPLE_SPEC = (
    Path(__file__).resolve().parent.parent
    / "examples"
    / "recursive_research"
    / "research.swarm.json"
)


def _report(summary: str) -> dict:
    return {"summary": summary, "sources": ["https://example.org/source-1"]}


def _register_recursive_handlers(runtime):
    """Register spawning coordinator/researcher handlers on a runtime."""
    coordinator = next(
        d for d in runtime.list_agents() if d.name == "coordinator"
    )
    researcher = next(d for d in runtime.list_agents() if d.name == "researcher")

    def researcher_handler(context, task):
        if task.depth < 2:
            session = runtime.session_for(task)
            handle = session.spawn(
                researcher,
                TaskSpec(
                    input={"question": context.task_input.get("question", "")},
                    protocol="research-report/v1",
                ),
                limits=ChildLimits(max_tokens=5000),
            )
            results = session.wait([handle], mode="all", timeout=30)
            child = results[0].summary if results else "no result"
            return _report(f"Researched (depth {task.depth}): {child}")
        return _report(f"Leaf research (depth {task.depth})")

    def coordinator_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input.get("question", "")},
                protocol="research-report/v1",
            ),
            limits=ChildLimits(max_tokens=20000),
            idempotency_key="research-1",
        )
        results = session.wait([handle], mode="all", timeout=30)
        child = results[0].summary if results else "no result"
        return _report(f"Coordinated: {child}")

    runtime.register_definition(
        coordinator, handler=coordinator_handler
    )
    runtime.register_definition(researcher, handler=researcher_handler)
    return coordinator, researcher


def test_first_increment_from_blueprint_end_to_end():
    """§16.2: from_blueprint -> run -> root/child/grandchild, all succeeded."""
    if not EXAMPLE_SPEC.exists():
        pytest.skip(f"example spec missing: {EXAMPLE_SPEC}")
    runtime = SwarmRuntime.from_blueprint(
        str(EXAMPLE_SPEC), store=InMemoryRunStore()
    )
    assert {d.name for d in runtime.list_agents()} == {"coordinator", "researcher"}
    _register_recursive_handlers(runtime)
    result = runtime.run(
        workflow="recursive-research",
        input={"question": "Compare approaches to recursive delegation."},
        idempotency_key="research-request-001",
    )
    assert result.status == TaskState.SUCCEEDED
    assert "Leaf research (depth 2)" in result.summary
    assert len(result.sources) >= 1
    run_id = runtime.get_task(result.task_id).run_id
    tree = runtime.task_tree(run_id)
    assert len(tree["children"]) == 1
    assert len(tree["children"][0]["children"]) == 1
    assert tree["children"][0]["children"][0]["children"] == []
    text = runtime.task_tree_text(run_id)
    assert text.count("[succeeded]") == 3


def test_deepagents_definition_uses_mock_handler():
    """A spec researcher declared with backend deepagents executes locally
    through the native mock handler (Phase 1 stand-in) and produces a
    valid research report."""
    plan = compile_spec(default_recursive_research_spec())
    runtime = SwarmRuntime.from_spec(plan, store=InMemoryRunStore())
    researcher = next(d for d in runtime.list_agents() if d.name == "researcher")
    assert researcher.backend == "deepagents"
    run = runtime.create_run({"question": "mock handler"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    handle = session.spawn(
        researcher,
        TaskSpec(input={"question": "mock handler"}, protocol="research-report/v1"),
    )
    results = runtime.wait([handle], mode="all", timeout=10)
    assert len(results) == 1
    assert results[0].status == TaskState.SUCCEEDED
    assert len(results[0].sources) == 2


def test_from_spec_without_store_uses_plan_storage(tmp_path):
    """from_spec with no store opens the plan's sqlite storage path."""
    plan = compile_spec(default_recursive_research_spec())
    plan.storage_path = str(tmp_path / "runs.db")
    runtime = SwarmRuntime.from_spec(plan)
    run = runtime.create_run({"question": "durable"})
    assert (tmp_path / "runs.db").exists()
    assert runtime.store.get_run(run.id) is not None
    assert runtime.store.recover()["runs"] == 1


def test_concurrent_spawns_cannot_violate_allocations():
    """Five concurrent spawns against a 1000-token run, each reserving
    400 tokens with a slow handler: exactly two are admitted, three raise
    BudgetError, refused spawns create no task, and the ledger invariant
    (settled + reserved <= root) holds throughout."""
    from pyagent_swarm.contracts import AgentDefinition

    runtime = SwarmRuntime(
        store=InMemoryRunStore(), limits=RunLimits(total_tokens=1000)
    )
    sleeper = AgentDefinition.create(
        namespace="swarm",
        name="sleeper",
        version="1.0.0",
        backend="native",
        instructions="Sleep.",
        tools=[],
        protocols=("research-report/v1",),
    )

    def handler(context, task):
        time.sleep(2)
        return _report("slept")

    runtime.register_definition(sleeper, handler=handler)
    run = runtime.create_run({"question": "budget"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    barrier = threading.Barrier(5)
    outcomes: list = []

    def attempt(i: int):
        barrier.wait(timeout=10)
        try:
            handle = session.spawn(
                sleeper,
                TaskSpec(
                    input={"question": f"q{i}"}, protocol="research-report/v1"
                ),
                limits=ChildLimits(max_tokens=400),
            )
            outcomes.append(("ok", handle))
        except BudgetError as exc:
            outcomes.append(("budget", exc))

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    ok = [handle for kind, handle in outcomes if kind == "ok"]
    refused = [exc for kind, exc in outcomes if kind == "budget"]
    assert len(ok) == 2, outcomes
    assert len(refused) == 3, outcomes
    # The runtime's per-run ledger is the invariant's owner.
    ledger = runtime._ledgers[run.id]
    ledger.check_invariant()
    assert ledger.total_tokens() <= 1000
    # Refused spawns created no task: root + two children only.
    assert len(runtime.store.list_tasks(run.id)) == 3
    results = runtime.wait(ok, mode="all", timeout=10)
    assert len(results) == 2
    assert all(r.status == TaskState.SUCCEEDED for r in results)
    ledger.check_invariant()
    assert ledger.total_tokens() <= 1000


def test_waiting_parent_does_not_block_child():
    """A parent handler that spawns a slow child and waits must see the
    child run *during* the wait: the child finishes inside the parent's
    wait window, and the run completes instead of deadlocking."""
    from pyagent_swarm.contracts import AgentDefinition

    runtime = SwarmRuntime(store=InMemoryRunStore())
    leaf = AgentDefinition.create(
        namespace="swarm",
        name="leaf",
        version="1.0.0",
        backend="native",
        instructions="Slow leaf.",
        tools=[],
        protocols=("research-report/v1",),
    )
    parent = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Waiting parent.",
        tools=[],
        protocols=("research-report/v1",),
    )
    marks: dict = {}

    def leaf_handler(context, task):
        time.sleep(0.5)
        marks["leaf_end"] = time.monotonic()
        return _report("leaf done")

    def parent_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            leaf, TaskSpec(input={"question": "x"}, protocol="research-report/v1")
        )
        marks["wait_start"] = time.monotonic()
        results = session.wait([handle], mode="all", timeout=30)
        marks["wait_end"] = time.monotonic()
        assert results and results[0].status == TaskState.SUCCEEDED
        return _report("parent done")

    runtime.register_definition(parent, handler=parent_handler)
    runtime.register_definition(leaf, handler=leaf_handler)
    result = runtime.run(
        workflow="waiting-parent", input={"question": "waiting"}
    )
    assert result.status == TaskState.SUCCEEDED
    # The parent waited ~0.5s (it did not return instantly) and the leaf
    # finished inside that window: the child ran while the parent waited.
    assert marks["wait_end"] - marks["wait_start"] >= 0.4
    assert marks["wait_start"] <= marks["leaf_end"] <= marks["wait_end"]
