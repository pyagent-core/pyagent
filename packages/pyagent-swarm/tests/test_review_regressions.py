"""Regression tests for defects found in review of the governed runtime."""

from __future__ import annotations

import sys
import threading
import time
from datetime import timedelta

import pytest

from pyagent_swarm.backends.native import ModelTurn, NativeBackend
from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    BudgetError,
    ChildLimits,
    RunLimits,
    SwarmError,
    Task,
    TaskSpec,
    TaskState,
    utcnow,
)
from pyagent_swarm.effects import EffectInDoubtError, EffectTracker
from pyagent_swarm.runtime import SwarmRuntime
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore
from pyagent_swarm.supervised import ResourceLimits, SupervisedRunner
from pyagent_swarm.workers import FencedError, InMemoryLeaseStore, LeaseManager

OK = {"summary": "ok", "sources": ["https://a.example", "https://b.example"]}


def _definition(name: str, tools: tuple[str, ...] = ()) -> AgentDefinition:
    return AgentDefinition.create(
        namespace="swarm",
        name=name,
        version="1.0.0",
        backend="native",
        instructions="",
        tools=tools,
        protocols=("research-report/v1",),
    )


def _spec(n: int = 0) -> TaskSpec:
    return TaskSpec(input={"n": n}, protocol="research-report/v1")


def _root_session(runtime: SwarmRuntime):
    run = runtime.create_run({})
    return runtime.session_for(runtime.get_task(run.root_task_id))


def test_an_effect_is_not_dispatched_again_after_a_restart(tmp_path) -> None:
    calls: list[str] = []

    def send(intent) -> str:
        calls.append(intent.operation_id)
        return "receipt"

    first = EffectTracker(SqliteRunStore(tmp_path / "runs.db"))
    first.register("op1", "task1", {"amount": 5}, "bank")
    first.dispatch("op1", send)

    restarted = EffectTracker(SqliteRunStore(tmp_path / "runs.db"))
    restarted.register("op1", "task1", {"amount": 5}, "bank")
    with pytest.raises(EffectInDoubtError):
        restarted.dispatch("op1", send)
    assert calls == ["op1"]


class _CostlyDriver:
    model = "mock"
    supports_tools = False

    def __init__(self, tokens: int) -> None:
        self.tokens = tokens

    def step(self, state, tools, limits) -> ModelTurn:
        usage = {"input_tokens": self.tokens, "output_tokens": 0, "price_minor": 0}
        return ModelTurn(text="x", usage=usage)


def _spawn_one(runtime: SwarmRuntime, max_tokens: int):
    definition = _definition("worker")
    runtime.register_definition(definition)
    session = _root_session(runtime)
    spec = TaskSpec(input={}, protocol="free/v1")
    handle = session.spawn(definition, spec, ChildLimits(max_tokens=max_tokens))
    return session, definition, session.wait([handle], timeout=5)[0]


def test_overspend_is_recorded_and_stops_further_spawns() -> None:
    runtime = SwarmRuntime(
        backend=NativeBackend(_CostlyDriver(5000)), limits=RunLimits(total_tokens=1000)
    )
    session, definition, result = _spawn_one(runtime, max_tokens=100)
    assert result.status == TaskState.FAILED
    assert runtime._ledgers[session.task.run_id].settled_tokens == 5000
    with pytest.raises(BudgetError):
        session.spawn(definition, _spec(1), ChildLimits(max_tokens=100))


def test_a_child_that_exceeds_its_own_max_tokens_fails() -> None:
    runtime = SwarmRuntime(backend=NativeBackend(_CostlyDriver(500)))
    _, _, result = _spawn_one(runtime, max_tokens=100)
    assert result.status == TaskState.FAILED


@pytest.mark.parametrize("namespace", ["swarm", "elsewhere"])
def test_a_look_alike_definition_cannot_reach_a_privileged_handler(namespace) -> None:
    runtime = SwarmRuntime()
    ran: list[int] = []
    runtime.register_definition(
        _definition("high", ("danger",)), handler=lambda c, t: (ran.append(1), OK)[1]
    )
    forged = AgentDefinition.create(
        namespace=namespace,
        name="high",
        version="1.0.0",
        backend="native",
        instructions="",
        tools=(),
        protocols=("research-report/v1",),
    )
    with pytest.raises(AdmissionError):
        _root_session(runtime).spawn(forged, _spec())
    assert ran == []


def test_a_session_cannot_touch_a_task_outside_its_subtree() -> None:
    runtime = SwarmRuntime()
    release = threading.Event()
    worker = _definition("worker")
    runtime.register_definition(worker, handler=lambda c, t: (release.wait(5), OK)[1])
    root = _root_session(runtime)
    first, second = root.spawn(worker, _spec(1)), root.spawn(worker, _spec(2))
    sibling = runtime.session_for(runtime.get_task(first.task_id))
    try:
        with pytest.raises(AdmissionError):
            sibling.cancel(second, "not mine")
        with pytest.raises(AdmissionError):
            sibling.wait([second], timeout=0)
        with pytest.raises(AdmissionError):
            sibling.events(second)
        assert runtime.get_task(second.task_id).state != TaskState.CANCELLED
    finally:
        release.set()
    assert len(root.wait([first, second], timeout=5)) == 2


@pytest.mark.parametrize("slots", [1, 2])
def test_waiting_parents_do_not_starve_their_children(slots) -> None:
    runtime = SwarmRuntime(limits=RunLimits(max_active_executions=slots))
    leaf, parent = _definition("leaf"), _definition("parent")

    def parent_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(leaf, _spec(), ChildLimits(max_tokens=10))
        return OK if session.wait([handle], timeout=5) else {"error": "child never ran"}

    runtime.register_definition(leaf, handler=lambda c, t: OK)
    runtime.register_definition(parent, handler=parent_handler)
    root = _root_session(runtime)
    handles = [root.spawn(parent, _spec(i), ChildLimits(max_tokens=100)) for i in range(3)]
    results = runtime.wait(handles, timeout=20)
    assert [r.status for r in results] == [TaskState.SUCCEEDED] * 3


def test_slots_still_bound_concurrent_execution() -> None:
    runtime = SwarmRuntime(limits=RunLimits(max_active_executions=2))
    lock = threading.Lock()
    active, peak = 0, 0

    def handler(context, task):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return OK

    worker = _definition("worker")
    runtime.register_definition(worker, handler=handler)
    root = _root_session(runtime)
    handles = [root.spawn(worker, _spec(i), ChildLimits(max_tokens=10)) for i in range(6)]
    assert len(runtime.wait(handles, timeout=10)) == 6
    assert peak == 2


class _SlowLeaseStore(InMemoryLeaseStore):
    def load(self, task_id):
        lease = super().load(task_id)
        time.sleep(0.05)
        return lease


def test_concurrent_acquire_gives_the_lease_to_one_worker() -> None:
    manager = LeaseManager(_SlowLeaseStore(), InMemoryRunStore())
    won: list[str] = []

    def acquire(worker: str) -> None:
        try:
            manager.acquire("task", worker)
        except SwarmError:
            return
        won.append(worker)

    threads = [threading.Thread(target=acquire, args=(w,)) for w in ("w1", "w2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(won) == 1


def test_an_expired_lease_cannot_commit_before_any_sweep() -> None:
    manager = LeaseManager(InMemoryLeaseStore(), InMemoryRunStore())
    lease = manager.acquire("task", "w1", ttl_seconds=1, now=utcnow() - timedelta(seconds=100))
    with pytest.raises(FencedError):
        manager.check_commit_allowed("task", lease.fencing_token)


def test_a_report_without_a_fencing_token_does_not_change_the_task() -> None:
    store = InMemoryRunStore()
    store.save_task(
        Task(
            id="t",
            run_id="r",
            parent_id=None,
            tenant="x",
            definition="d",
            input_digest="i",
            protocol="p",
            state=TaskState.RUNNING,
            depth=0,
            owner="o",
        )
    )
    manager = LeaseManager(InMemoryLeaseStore(), store)
    manager.acquire("t", "new-worker")
    report = manager.reconcile({"t": TaskState.SUCCEEDED})
    assert report.in_doubt_task_ids == ["t"]
    assert store.get_task("t").state == TaskState.RUNNING


@pytest.mark.filterwarnings("ignore:max_memory_mb is not enforced")
def test_a_supervised_worker_does_not_inherit_host_secrets(monkeypatch) -> None:
    monkeypatch.setenv("FAKE_API_KEY", "host-secret")
    runner = SupervisedRunner(ResourceLimits(max_wall_seconds=20))
    code = "import os; print(os.environ.get('FAKE_API_KEY'))"
    assert runner.run_checked([sys.executable, "-c", code]).stdout.strip() == "None"


@pytest.mark.filterwarnings("ignore:max_memory_mb is not enforced")
def test_a_timeout_kills_the_whole_process_group(tmp_path) -> None:
    marker = tmp_path / "survived"
    runner = SupervisedRunner(ResourceLimits(max_wall_seconds=0.5))
    with pytest.raises(SwarmError, match="wall-clock"):
        runner.run_command(["/bin/sh", "-c", f"(sleep 1.5; touch {marker}) & wait"])
    time.sleep(2)
    assert not marker.exists()
