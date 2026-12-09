"""Regression tests for the second round of review defects."""

from __future__ import annotations

import io
import json
import sys
import threading
import types
import urllib.request
from contextlib import contextmanager
from datetime import timedelta

import pytest

from pyagent_swarm.backends.deepagents import DeepAgentsBackend
from pyagent_swarm.backends.native import ModelTurn, NativeBackend
from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    BudgetError,
    ChildLimits,
    EffectIntent,
    EffectStatus,
    IdempotencyConflict,
    RunLimits,
    SwarmError,
    Task,
    TaskSpec,
    TaskState,
    utcnow,
)
from pyagent_swarm.integrations.a2a import (
    PINNED_A2A_VERSION,
    A2AServer,
    AgentCard,
    CancellationStatus,
    RemoteAgentClient,
    _RemoteTaskRecord,
    _sign,
)
from pyagent_swarm.integrations.mcp import MCPError, MCPGateway
from pyagent_swarm.retention import RetentionJob, RetentionPolicy
from pyagent_swarm.runtime import SwarmRuntime
from pyagent_swarm.spec import compile_spec, default_recursive_research_spec
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore
from pyagent_swarm.supervised import GatewayCredentialBroker
from pyagent_swarm.workers import (
    FencedError,
    InMemoryLeaseStore,
    LeaseManager,
    PostgresLeaseStore,
)

OK = {"summary": "ok", "sources": ["https://a.example", "https://b.example"]}
SECRET = "s3cr3t-value"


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


def _spec(n: int = 0, protocol: str = "research-report/v1") -> TaskSpec:
    return TaskSpec(input={"n": n}, protocol=protocol)


def _root_session(runtime: SwarmRuntime, **kwargs):
    run = runtime.create_run({}, **kwargs)
    return runtime.session_for(runtime.get_task(run.root_task_id))


class _Driver:
    """Reports fixed usage, optionally after waiting to be released."""

    model = "mock"
    supports_tools = False

    def __init__(self, tokens: int = 0, price: int = 0, release=None) -> None:
        self.tokens, self.price, self.release = tokens, price, release
        self.started = threading.Event()

    def step(self, state, tools, limits) -> ModelTurn:
        self.started.set()
        if self.release is not None:
            self.release.wait(5)
        usage = {"input_tokens": self.tokens, "output_tokens": 0, "price_minor": self.price}
        return ModelTurn(text="x", usage=usage)


# -- 1-3: tools and secrets -------------------------------------------------


def test_deep_agents_get_only_the_backend_tools_they_declare(monkeypatch) -> None:
    built: list[list[str]] = []
    fake = types.ModuleType("deepagents")
    fake.create_deep_agent = lambda **kw: built.append([t.__name__ for t in kw["tools"]])
    monkeypatch.setitem(sys.modules, "deepagents", fake)

    def swarm_spawn() -> None: ...
    def search() -> None: ...
    def delete_everything() -> None: ...

    backend = object.__new__(DeepAgentsBackend)  # the SDK is not needed here
    backend._agents, backend._model, backend._permissions = {}, None, []
    backend._checkpointer, backend._spawn_tool = None, swarm_spawn
    backend._extra_tools = [search, delete_everything]
    backend._agent_for(_definition("reader", ("search",)))
    assert built == [["swarm_spawn", "search"]]


def test_mcp_error_messages_do_not_carry_credentials() -> None:
    gateway = MCPGateway(tenant="t", command=["x"], credentials={"tool": {"key": SECRET}})
    gateway._proc = types.SimpleNamespace(stdin=io.StringIO())
    gateway._responses.put({"id": 1, "error": {"code": 1, "message": f"bad key {SECRET}"}})
    with pytest.raises(MCPError) as caught:
        gateway._request("tools/call", {})
    assert SECRET not in str(caught.value)


def test_the_credential_broker_redacts_nested_values_and_errors() -> None:
    broker = GatewayCredentialBroker()
    handle = broker.register("api", SECRET)
    result = broker.invoke(
        handle, lambda secret, payload: {"a": [{"b": f"x {secret}"}], "c": (secret.encode(),)}
    )
    assert SECRET not in repr(result)
    assert SECRET not in repr(broker.invoke(handle, lambda secret, payload: [secret]))

    def fail(secret, payload):
        raise ValueError(f"rejected {secret}")

    with pytest.raises(SwarmError) as caught:
        broker.invoke(handle, fail)
    assert SECRET not in str(caught.value)
    assert caught.value.__suppress_context__


# -- 4-7: deadline, cancellation --------------------------------------------


def test_the_run_deadline_cancels_the_run() -> None:
    release = threading.Event()
    runtime = SwarmRuntime(limits=RunLimits(deadline_seconds=1))
    runtime.register_definition(
        _definition("coordinator"), handler=lambda c, t: (release.wait(10), OK)[1]
    )
    try:
        result = runtime.run("w", {}, idempotency_key="k")
        run = runtime.create_run({}, idempotency_key="k")
        root = runtime.get_task(run.root_task_id)
        assert result.status == TaskState.FAILED
        assert root.state == TaskState.CANCELLED
        with pytest.raises(AdmissionError):
            runtime.session_for(root).spawn(_definition("coordinator"), _spec())
    finally:
        release.set()


def test_nothing_is_admitted_after_the_deadline() -> None:
    runtime = SwarmRuntime()
    worker = _definition("worker")
    runtime.register_definition(worker, handler=lambda c, t: OK)
    session = _root_session(runtime)
    runtime.get_run(session.task.run_id).deadline = utcnow() - timedelta(seconds=1)
    with pytest.raises(AdmissionError, match="deadline"):
        session.spawn(worker, _spec())


def test_a_child_cannot_be_spawned_while_its_parent_is_being_cancelled() -> None:
    release = threading.Event()
    runtime = SwarmRuntime()
    worker = _definition("worker")
    runtime.register_definition(worker, handler=lambda c, t: (release.wait(5), OK)[1])
    root = _root_session(runtime)
    parent = runtime.get_task(root.spawn(worker, _spec(1)).task_id)
    session = runtime.session_for(parent)
    child = session.spawn(worker, _spec(2), ChildLimits(max_tokens=10))
    refused: list[bool] = []
    cancel = runtime.cancel_task

    def cancel_and_probe(task_id, reason):
        if task_id == child.task_id:  # the parent's cancellation is mid-flight
            try:
                session.spawn(worker, _spec(3), ChildLimits(max_tokens=10))
                refused.append(False)
            except AdmissionError:
                refused.append(True)
        return cancel(task_id, reason)

    runtime.cancel_task = cancel_and_probe
    try:
        runtime.cancel_task(parent.id, "stop")
        assert refused == [True]
    finally:
        release.set()


def test_a_cancelled_task_keeps_its_reservation_until_it_reports_usage() -> None:
    release = threading.Event()
    driver = _Driver(tokens=70, release=release)
    runtime = SwarmRuntime(backend=NativeBackend(driver))
    worker = _definition("worker")
    runtime.register_definition(worker)
    session = _root_session(runtime)
    handle = session.spawn(worker, _spec(protocol="free/v1"), ChildLimits(max_tokens=100))
    assert driver.started.wait(5)
    ledger = runtime._ledgers[session.task.run_id]
    session.cancel(handle, "stop")
    assert ledger.reserved_tokens() == 100
    release.set()
    session.wait([handle], timeout=5)
    assert (ledger.reserved_tokens(), ledger.settled_tokens) == (0, 70)


def test_a_backend_that_polls_for_cancellation_is_connected() -> None:
    class Polling(NativeBackend):
        is_cancelled = None

    runtime = SwarmRuntime(backend=Polling())
    session = _root_session(runtime)
    assert runtime.backend.is_cancelled(session.task.id) is False
    runtime.cancel_task(session.task.id, "stop")
    assert runtime.backend.is_cancelled(session.task.id) is True


# -- 8-10: idempotency, restart, storage ------------------------------------


def test_spawn_keys_are_scoped_to_the_parent_and_definition() -> None:
    release = threading.Event()
    runtime = SwarmRuntime()
    worker, other = _definition("worker"), _definition("other")
    for definition in (worker, other):
        runtime.register_definition(definition, handler=lambda c, t: (release.wait(5), OK)[1])
    root = _root_session(runtime)
    first = runtime.session_for(runtime.get_task(root.spawn(worker, _spec(1)).task_id))
    second = runtime.session_for(runtime.get_task(root.spawn(worker, _spec(2)).task_id))
    small = ChildLimits(max_tokens=10)
    try:
        a = first.spawn(worker, _spec(9), small, idempotency_key="k")
        b = second.spawn(worker, _spec(9), small, idempotency_key="k")
        assert a.task_id != b.task_id
        assert first.spawn(worker, _spec(9), small, idempotency_key="k").task_id == a.task_id
        with pytest.raises(IdempotencyConflict):
            first.spawn(other, _spec(9), small, idempotency_key="k")
    finally:
        release.set()


def test_a_restart_restores_budget_and_idempotency(tmp_path) -> None:
    worker = _definition("worker")
    limits = RunLimits(total_tokens=1000)
    spec = _spec(protocol="free/v1")

    def start() -> SwarmRuntime:
        runtime = SwarmRuntime(
            store=SqliteRunStore(tmp_path / "runs.db"),
            backend=NativeBackend(_Driver(tokens=600)),
            limits=limits,
        )
        runtime.register_definition(worker)
        return runtime

    before = start()
    session = _root_session(before, idempotency_key="run-key")
    child = session.spawn(worker, spec, ChildLimits(max_tokens=700), idempotency_key="k")
    session.wait([child], timeout=5)

    after = start()
    restored = _root_session(after, idempotency_key="run-key")
    assert restored.task.run_id == session.task.run_id
    assert after._ledgers[restored.task.run_id].settled_tokens == 600
    again = restored.spawn(worker, spec, ChildLimits(max_tokens=700), idempotency_key="k")
    assert again.task_id == child.task_id
    assert restored.wait([again], timeout=5)[0].status == TaskState.SUCCEEDED
    with pytest.raises(BudgetError):
        restored.spawn(worker, _spec(1), ChildLimits(max_tokens=500))


def test_a_run_interrupted_by_a_restart_is_not_executed_again(tmp_path) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    before = SwarmRuntime(store=store)
    run = before.create_run({}, idempotency_key="k")
    root = before.get_task(run.root_task_id)
    before._transition(root, TaskState.RUNNING, fencing_token="f")
    after = SwarmRuntime(store=SqliteRunStore(tmp_path / "runs.db"))
    with pytest.raises(SwarmError, match="interrupted"):
        after.run("w", {}, idempotency_key="k")


def test_a_store_that_cannot_open_is_an_error(tmp_path) -> None:
    plan = compile_spec(default_recursive_research_spec())
    plan.storage_path = str(tmp_path)  # a directory, not a database file
    with pytest.raises(SwarmError, match="SQLite"):
        SwarmRuntime.from_spec(plan)


# -- 11: retention ----------------------------------------------------------


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_retention_keeps_unfinished_tasks_and_effect_records(tmp_path, kind) -> None:
    store = InMemoryRunStore() if kind == "memory" else SqliteRunStore(tmp_path / "r.db")
    long_ago = utcnow() - timedelta(days=100)
    for task_id, state in (("done", TaskState.SUCCEEDED), ("busy", TaskState.RUNNING)):
        task = Task(id=task_id, run_id="r", state=state)
        task.created_at = long_ago
        store.save_task(task)
    store.save_effect(
        EffectIntent(id="e", operation_id="op", task_id="done", status=EffectStatus.ACKNOWLEDGED)
    )
    RetentionJob(store, RetentionPolicy(tasks_days=90)).run(dry_run=False)
    assert store.get_task("done") is None
    assert store.get_task("busy") is not None
    assert store.get_effect_by_operation("op") is not None


# -- 12-13: A2A -------------------------------------------------------------


@contextmanager
def _a2a_server():
    card = AgentCard(name="d", url="", version="1.0.0")
    server = A2AServer("127.0.0.1", 0, "k", card, lambda task, cancel: {"summary": "ok"})
    server.start()
    card.url = server.url
    try:
        yield server, RemoteAgentClient(card, tenant="t", secret="k", base_url=server.url)
    finally:
        server.stop()


def test_a2a_refuses_calls_without_a_live_registration() -> None:
    with _a2a_server() as (server, client):
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "x"}}
        ).encode()
        request = urllib.request.Request(
            server.url + "/",
            data=body,
            headers={
                "X-A2A-Version": PINNED_A2A_VERSION,
                "X-A2A-Signature": _sign(b"k", "POST", "/", body),
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.loads(response.read())["error"]["code"] == -32003

        delegation = client.delegate({"question": "q"}, idempotency_key="one")
        first = client.registration_id
        server._registrations[first]["leaseExpiry"] = 0  # lapses on the server
        client.get_remote_task(delegation.remote_task_id)
        assert client.registration_id != first


def test_a2a_never_confirms_a_cancel_for_a_task_that_goes_on_to_run() -> None:
    ran: list[int] = []
    replies: list[dict] = []
    card = AgentCard(name="d", url="", version="1.0.0")
    server = A2AServer("127.0.0.1", 0, "k", card, lambda task, cancel: (ran.append(1), {})[1])
    cancelling = threading.Thread(target=lambda: replies.append(server._rpc_cancel({"id": "t1"})))

    class Racing(_RemoteTaskRecord):
        def set_state_locked(self, state):
            if state == "working":  # cancel arrives just as execution starts
                cancelling.start()
                cancelling.join(0.2)
            return super().set_state_locked(state)

    record = Racing("t1", "c1", {})
    server._tasks["t1"] = record
    server._execute_task(record)
    cancelling.join(5)
    assert ran == [1]
    assert replies[0]["cancellation"]["status"] != CancellationStatus.CONFIRMED


# -- cost caps and lease updates --------------------------------------------


def test_a_child_cost_cap_is_reserved_and_enforced() -> None:
    release = threading.Event()
    driver = _Driver(price=80, release=release)
    runtime = SwarmRuntime(backend=NativeBackend(driver), limits=RunLimits(total_cost_minor=100))
    worker = _definition("worker")
    runtime.register_definition(worker)
    session = _root_session(runtime)
    capped = ChildLimits(max_tokens=10, max_cost_minor=60)
    handle = session.spawn(worker, _spec(1, "free/v1"), capped)
    with pytest.raises(BudgetError, match="cost"):
        session.spawn(worker, _spec(2, "free/v1"), capped)
    release.set()
    assert session.wait([handle], timeout=5)[0].status == TaskState.FAILED


class _ReacquiredStore(InMemoryLeaseStore):
    """Another worker takes the lease just before a conditional write."""

    take_over = False

    def update_held(self, lease, now=None, *, expired=False):
        if self.take_over:
            later = utcnow() + timedelta(hours=1)
            self.acquire(lease.task_id, "w2", "other", later, later)
        return super().update_held(lease, now, expired=expired)


@pytest.mark.parametrize("operation", ["renew", "release", "expire_stale"])
def test_lease_updates_do_not_overwrite_a_new_holder(operation) -> None:
    leases = _ReacquiredStore()
    manager = LeaseManager(leases, InMemoryRunStore())
    lease = manager.acquire("t", "w1", ttl_seconds=60)
    leases.take_over = True
    if operation == "renew":
        with pytest.raises(FencedError):
            manager.renew(lease)
    elif operation == "release":
        manager.release(lease)
    else:
        assert manager.expire_stale(utcnow() + timedelta(seconds=120)) == []
    held = leases.load("t")
    assert (held.worker_id, held.state, held.fencing_token) == ("w2", "held", 2)


def test_a_released_lease_cannot_be_renewed() -> None:
    manager = LeaseManager(InMemoryLeaseStore(), InMemoryRunStore())
    lease = manager.acquire("t", "w1")
    manager.release(lease)
    with pytest.raises(SwarmError, match="released"):
        manager.renew(lease)


def test_postgres_lease_statements_match_their_parameters() -> None:
    """Not a live test: it only checks placeholders against parameters."""
    statements: list[tuple[str, int]] = []

    class Cursor:
        rowcount = 1

        def execute(self, sql, params):
            statements.append((sql, len(params)))

        def fetchone(self):
            return (1,)

    class Store:
        lock = threading.RLock()

        @contextmanager
        def transaction(self):
            yield Cursor()

    leases = PostgresLeaseStore(Store())
    lease = leases.acquire("t", "w", "token", utcnow(), utcnow())
    leases.update_held(lease)
    leases.update_held(lease, utcnow())
    leases.update_held(lease, utcnow(), expired=True)
    assert all(sql.count("%s") == count for sql, count in statements)
