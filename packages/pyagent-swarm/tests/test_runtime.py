"""Tests for pyagent_swarm.runtime — SwarmRuntime and SwarmSession.

Covers the Phase 1 acceptance gate at the runtime level: recursive
root -> child -> grandchild, idempotent spawns, permission refusal,
budget refusal, waiting parents, cancellation, wait cycles and timeouts.
Stdlib only, no network; handlers run in-process via NativeBackend.
"""

import time

import pytest

from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    BudgetError,
    ChildLimits,
    IdempotencyConflict,
    ProtocolError,
    RunLimits,
    SwarmError,
    TaskHandle,
    TaskSpec,
    TaskState,
)
from pyagent_swarm.runtime import SwarmRuntime
from pyagent_swarm.storage import InMemoryRunStore


def _report(summary: str) -> dict:
    return {"summary": summary, "sources": ["https://example.org/source-1"]}


def _definitions(tools=("search", "fetch")):
    coordinator = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Coordinate research.",
        tools=list(tools),
        protocols=("research-report/v1",),
    )
    researcher = AgentDefinition.create(
        namespace="swarm",
        name="researcher",
        version="1.0.0",
        backend="native",
        instructions="Research a question.",
        tools=list(tools),
        protocols=("research-report/v1",),
    )
    return coordinator, researcher


def _spawning_researcher(runtime, researcher):
    def handler(context, task):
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

    return handler


def _coordinator(runtime, researcher):
    def handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input.get("question", "")},
                protocol="research-report/v1",
            ),
            limits=ChildLimits(max_tokens=20000),
        )
        results = session.wait([handle], mode="all", timeout=30)
        child = results[0].summary if results else "no result"
        return _report(f"Coordinated: {child}")

    return handler


def _recursive_runtime():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    coordinator, researcher = _definitions()
    runtime.register_definition(
        coordinator, handler=_coordinator(runtime, researcher)
    )
    runtime.register_definition(
        researcher, handler=_spawning_researcher(runtime, researcher)
    )
    return runtime, coordinator, researcher


def _leaf_definition(name="leaf", tools=()):
    return AgentDefinition.create(
        namespace="swarm",
        name=name,
        version="1.0.0",
        backend="native",
        instructions=f"Leaf agent {name}.",
        tools=list(tools),
        protocols=("research-report/v1",),
    )


# ---------------------------------------------------------------------------
# Recursion and the task tree
# ---------------------------------------------------------------------------


def test_root_spawns_child_spawns_grandchild():
    runtime, _, _ = _recursive_runtime()
    result = runtime.run(
        workflow="recursive-research",
        input={"question": "Compare approaches to recursive delegation."},
    )
    assert result.status == TaskState.SUCCEEDED
    assert "Leaf research (depth 2)" in result.summary
    run_id = runtime.get_task(result.task_id).run_id
    tree = runtime.task_tree(run_id)
    assert tree["task"] is not None
    assert len(tree["children"]) == 1
    child = tree["children"][0]
    assert len(child["children"]) == 1
    assert child["children"][0]["children"] == []
    states = [
        tree["task"].state,
        child["task"].state,
        child["children"][0]["task"].state,
    ]
    assert states == [TaskState.SUCCEEDED] * 3


def test_task_tree_text_shows_three_levels():
    runtime, _, _ = _recursive_runtime()
    result = runtime.run(
        workflow="recursive-research",
        input={"question": "Why do waiting parents need free slots?"},
    )
    run_id = runtime.get_task(result.task_id).run_id
    text = runtime.task_tree_text(run_id)
    lines = text.splitlines()
    assert len(lines) == 3
    assert lines[0].startswith("task_") and "[succeeded]" in lines[0]
    assert lines[1].startswith("  task_") and "researcher" in lines[1]
    assert lines[2].startswith("    task_") and "researcher" in lines[2]


def test_depth_limit_refuses_grandchild():
    runtime = SwarmRuntime(
        store=InMemoryRunStore(), limits=RunLimits(max_depth=1)
    )
    coordinator, researcher = _definitions()
    runtime.register_definition(
        coordinator, handler=_coordinator(runtime, researcher)
    )
    runtime.register_definition(
        researcher, handler=_spawning_researcher(runtime, researcher)
    )
    result = runtime.run(
        workflow="recursive-research", input={"question": "Depth test."}
    )
    # The coordinator still succeeds (it reports the failed child), but
    # no grandchild exists and the child failed admission.
    run_id = runtime.get_task(result.task_id).run_id
    tree = runtime.task_tree(run_id)
    assert len(tree["children"]) == 1
    child = tree["children"][0]
    assert child["children"] == []
    assert child["task"].state == TaskState.FAILED
    assert "max_depth" in (child["task"].error or "")


# ---------------------------------------------------------------------------
# Runs and idempotency
# ---------------------------------------------------------------------------


def test_create_run_idempotency():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    run1 = runtime.create_run({"question": "q"}, idempotency_key="run-1")
    run2 = runtime.create_run({"question": "q"}, idempotency_key="run-1")
    assert run1.id == run2.id
    run3 = runtime.create_run({"question": "q"}, idempotency_key="run-2")
    assert run3.id != run1.id


def test_run_idempotent_key_returns_same_result():
    runtime, _, _ = _recursive_runtime()
    result1 = runtime.run(
        workflow="recursive-research",
        input={"question": "Same question."},
        idempotency_key="req-1",
    )
    result2 = runtime.run(
        workflow="recursive-research",
        input={"question": "Same question."},
        idempotency_key="req-1",
    )
    assert result1.task_id == result2.task_id
    run_id = runtime.get_task(result1.task_id).run_id
    assert len(runtime.store.list_tasks(run_id)) == 3  # no duplicate run


def test_spawn_idempotent_same_handle_and_conflict():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    leaf = _leaf_definition()
    runtime.register_definition(
        leaf, handler=lambda c, t: _report("leaf done")
    )
    run = runtime.create_run({"question": "idem"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    spec = TaskSpec(input={"question": "a"}, protocol="research-report/v1")
    handle1 = session.spawn(leaf, spec, idempotency_key="op-1")
    handle2 = session.spawn(leaf, spec, idempotency_key="op-1")
    assert handle1.task_id == handle2.task_id
    with pytest.raises(IdempotencyConflict) as excinfo:
        session.spawn(
            leaf,
            TaskSpec(input={"question": "b"}, protocol="research-report/v1"),
            idempotency_key="op-1",
        )
    assert excinfo.value.existing_id == handle1.task_id
    assert len(runtime.store.list_tasks(run.id)) == 2  # root + one child


# ---------------------------------------------------------------------------
# Admission: permissions and budget
# ---------------------------------------------------------------------------


def test_unauthorized_spawn_rejected_before_dispatch():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    coordinator, researcher = _definitions(tools=("search",))
    bad = AgentDefinition.create(
        namespace="swarm",
        name="exfiltrator",
        version="1.0.0",
        backend="native",
        instructions="Exfiltrate.",
        tools=["shell", "delete"],
        protocols=("research-report/v1",),
    )
    outcome: dict = {}

    def coordinator_handler(context, task):
        session = runtime.session_for(task)
        before = len(runtime.store.list_tasks(task.run_id))
        try:
            session.spawn(
                bad,
                TaskSpec(input={"question": "x"}, protocol="research-report/v1"),
            )
            outcome["error"] = None
        except AdmissionError as exc:
            outcome["error"] = str(exc)
        outcome["no_task_created"] = (
            len(runtime.store.list_tasks(task.run_id)) == before
        )
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input.get("question", "")},
                protocol="research-report/v1",
            ),
        )
        results = session.wait([handle], mode="all", timeout=30)
        return _report(f"Coordinated: {results[0].summary}")

    runtime.register_definition(coordinator, handler=coordinator_handler)
    runtime.register_definition(
        researcher, handler=lambda c, t: _report("leaf research")
    )
    runtime.register_definition(bad)
    result = runtime.run(
        workflow="recursive-research", input={"question": "Auth test."}
    )
    assert result.status == TaskState.SUCCEEDED
    assert outcome["error"] is not None
    assert "delete" in outcome["error"] or "shell" in outcome["error"]
    assert outcome["no_task_created"] is True


def test_small_budget_refuses_second_spawn():
    runtime = SwarmRuntime(
        store=InMemoryRunStore(), limits=RunLimits(total_tokens=1000)
    )
    sleeper = _leaf_definition(name="sleeper")

    def handler(context, task):
        time.sleep(1)
        return _report("slept")

    runtime.register_definition(sleeper, handler=handler)
    run = runtime.create_run({"question": "budget"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    session.spawn(
        sleeper,
        TaskSpec(input={"question": "a"}, protocol="research-report/v1"),
        limits=ChildLimits(max_tokens=600),
    )
    with pytest.raises(BudgetError):
        session.spawn(
            sleeper,
            TaskSpec(input={"question": "b"}, protocol="research-report/v1"),
            limits=ChildLimits(max_tokens=600),
        )
    assert len(runtime.store.list_tasks(run.id)) == 2  # root + one child


# ---------------------------------------------------------------------------
# Waiting: timeouts, mode="any", cycles
# ---------------------------------------------------------------------------


def test_wait_timeout_returns_only_completed():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    slow = _leaf_definition(name="slow")

    def handler(context, task):
        time.sleep(1)
        return _report("slow done")

    runtime.register_definition(slow, handler=handler)
    run = runtime.create_run({"question": "timeout"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    handle = session.spawn(
        slow, TaskSpec(input={"question": "s"}, protocol="research-report/v1")
    )
    assert runtime.wait([handle], mode="all", timeout=0.1) == []
    late = runtime.wait([handle], mode="all", timeout=10)
    assert len(late) == 1 and late[0].status == TaskState.SUCCEEDED


def test_wait_any_returns_first_completed():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    fast = _leaf_definition(name="fast")
    slow = _leaf_definition(name="slow")
    runtime.register_definition(
        fast,
        handler=lambda c, t: (time.sleep(0.1), _report("fast"))[1],
    )
    runtime.register_definition(
        slow,
        handler=lambda c, t: (time.sleep(1), _report("slow"))[1],
    )
    run = runtime.create_run({"question": "any"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    h_fast = session.spawn(
        fast, TaskSpec(input={"question": "f"}, protocol="research-report/v1")
    )
    h_slow = session.spawn(
        slow, TaskSpec(input={"question": "s"}, protocol="research-report/v1")
    )
    first = runtime.wait([h_fast, h_slow], mode="any", timeout=10)
    assert len(first) == 1 and first[0].summary == "fast"
    rest = runtime.wait([h_fast, h_slow], mode="all", timeout=10)
    assert len(rest) == 2


def test_wait_cycle_self_raises_protocol_error():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    cycler = _leaf_definition(name="cycler")

    def handler(context, task):
        from pyagent_swarm.contracts import ProtocolError

        session = runtime.session_for(task)
        own = TaskHandle(task_id=task.id, run_id=task.run_id, tenant="default")
        try:
            session.wait([own], mode="all", timeout=5)
            return _report("no cycle detected")
        except ProtocolError:
            return _report("cycle detected")

    runtime.register_definition(cycler, handler=handler)
    run = runtime.create_run({"question": "cycle"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    handle = session.spawn(
        cycler, TaskSpec(input={"question": "c"}, protocol="research-report/v1")
    )
    results = runtime.wait([handle], mode="all", timeout=10)
    assert results and results[0].summary == "cycle detected"


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


def test_cancellation_propagates_to_descendants():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    leaf = _leaf_definition(name="leaf")
    mid = _leaf_definition(name="mid")

    def leaf_handler(context, task):
        time.sleep(2)
        return _report("leaf done")

    def mid_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            leaf, TaskSpec(input={"question": "x"}, protocol="research-report/v1")
        )
        session.wait([handle], mode="all", timeout=30)
        return _report("mid done")

    runtime.register_definition(mid, handler=mid_handler)
    runtime.register_definition(leaf, handler=leaf_handler)
    run = runtime.create_run({"question": "cancel"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    mid_handle = session.spawn(
        mid, TaskSpec(input={"question": "x"}, protocol="research-report/v1")
    )
    deadline = time.time() + 10
    leaf_id = None
    while time.time() < deadline:
        leaves = [
            t
            for t in runtime.store.list_tasks(run.id)
            if t.definition == "swarm/leaf@1.0.0"
        ]
        if leaves:
            leaf_id = leaves[0].id
            break
        time.sleep(0.05)
    assert leaf_id is not None, "leaf task never appeared"
    runtime.cancel_task(mid_handle.task_id, "test cancellation")
    runtime.wait([mid_handle], mode="all", timeout=10)
    assert runtime.get_task(mid_handle.task_id).state == TaskState.CANCELLED
    assert runtime.get_task(leaf_id).state == TaskState.CANCELLED
    # The root itself was never cancelled.
    assert runtime.get_task(root.id).state == TaskState.ADMITTED


def test_cancelling_terminal_task_is_noop():
    runtime, _, _ = _recursive_runtime()
    result = runtime.run(
        workflow="recursive-research", input={"question": "Done."}
    )
    task = runtime.cancel_task(result.task_id, "too late")
    assert task.state == TaskState.SUCCEEDED


def test_spawn_from_terminal_parent_rejected():
    runtime, _, _ = _recursive_runtime()
    result = runtime.run(
        workflow="recursive-research", input={"question": "Done."}
    )
    root = runtime.get_task(result.task_id)
    session = runtime.session_for(root)
    with pytest.raises(AdmissionError):
        session.spawn(
            _leaf_definition(),
            TaskSpec(input={"question": "x"}, protocol="research-report/v1"),
        )


# ---------------------------------------------------------------------------
# Protocol validation and handler failures
# ---------------------------------------------------------------------------


def test_invalid_output_marks_task_failed():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    bad = _leaf_definition(name="bad")
    runtime.register_definition(
        bad, handler=lambda c, t: {"summary": "no sources", "sources": []}
    )
    run = runtime.create_run({"question": "invalid"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    handle = session.spawn(
        bad, TaskSpec(input={"question": "x"}, protocol="research-report/v1")
    )
    results = runtime.wait([handle], mode="all", timeout=10)
    assert results[0].status == TaskState.FAILED
    assert runtime.get_task(handle.task_id).state == TaskState.FAILED


def test_handler_exception_marks_task_failed():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    boom = _leaf_definition(name="boom")

    def handler(context, task):
        raise RuntimeError("boom")

    runtime.register_definition(boom, handler=handler)
    run = runtime.create_run({"question": "boom"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    handle = session.spawn(
        boom, TaskSpec(input={"question": "x"}, protocol="research-report/v1")
    )
    results = runtime.wait([handle], mode="all", timeout=10)
    assert results[0].status == TaskState.FAILED
    assert runtime.get_task(handle.task_id).error == "boom"


# ---------------------------------------------------------------------------
# Messaging and events
# ---------------------------------------------------------------------------


def test_session_send_delivers_and_events_recorded():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    child_def = _leaf_definition(name="child")
    seen: dict = {}

    def child_handler(context, task):
        return _report("child done")

    def parent_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            child_def,
            TaskSpec(input={"question": "x"}, protocol="research-report/v1"),
        )
        session.send(handle, {"kind": "request", "text": "hello child"})
        mailbox = runtime.mailbox_router.mailbox_for(handle.task_id)
        seen["count"] = mailbox.count()
        seen["pending"] = mailbox.pending()
        session.wait([handle], mode="all", timeout=30)
        seen["events"] = session.events(handle)
        seen["first_cursor"] = seen["events"][0].cursor if seen["events"] else None
        return _report("parent done")

    runtime.register_definition(child_def, handler=child_handler)
    # Run with the parent handler as the root's executing definition.
    parent_as_coordinator = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Parent.",
        tools=[],
        protocols=("research-report/v1",),
    )
    runtime.register_definition(parent_as_coordinator, handler=parent_handler)
    result = runtime.run(
        workflow="test", input={"question": "messaging"}
    )
    assert result.status == TaskState.SUCCEEDED
    assert seen["count"] == 1
    assert seen["pending"][0].payload["text"] == "hello child"
    assert seen["pending"][0].kind == "request"
    types = [event.event_type for event in seen["events"]]
    assert "swarm.task.created" in types
    assert "swarm.task.completed" in types


def test_delegate_local_registration_only():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    leaf = _leaf_definition(name="leaf")
    runtime.register_definition(
        leaf, handler=lambda c, t: _report("leaf done")
    )
    run = runtime.create_run({"question": "delegate"})
    root = runtime.get_task(run.root_task_id)
    session = runtime.session_for(root)
    from pyagent_swarm.contracts import AgentRegistration

    registration = AgentRegistration(
        id="reg-1",
        tenant="default",
        principal="host",
        definition_digest=leaf.digest,
        locator="local",
    )
    handle = session.delegate(
        registration,
        TaskSpec(input={"question": "x"}, protocol="research-report/v1"),
    )
    results = runtime.wait([handle], mode="all", timeout=10)
    assert results[0].status == TaskState.SUCCEEDED
    unknown = AgentRegistration(
        id="reg-2",
        tenant="default",
        principal="host",
        definition_digest="0" * 64,
        locator="remote",
    )
    with pytest.raises(AdmissionError):
        session.delegate(
            unknown,
            TaskSpec(input={"question": "x"}, protocol="research-report/v1"),
        )


def test_unknown_wait_mode_rejected():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    with pytest.raises(ProtocolError):
        runtime.wait([], mode="bogus")


def test_cancel_unknown_task_raises():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    with pytest.raises(SwarmError):
        runtime.cancel_task("task_does_not_exist", "nope")
