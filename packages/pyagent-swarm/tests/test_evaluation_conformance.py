"""Phase 6 evaluation — conformance suite (plan §17).

Contract, lifecycle, and protocol invariants, checked the same way
across backends (native, Deep Agents with the fake model) and stores
(in-memory, SQLite, Postgres when live): the same workload must
produce the same durable shape everywhere.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


import pytest

from pyagent_swarm.backends.native import MockModelDriver, NativeBackend
from pyagent_swarm.contracts import (
    AgentDefinition,
    ProtocolError,
    RunLimits,
    Task,
    TaskState,
)
from pyagent_swarm.protocols import (
    ProtocolStateMachine,
    TaskLifecycle,
    research_report_v1,
    validate_message,
    validate_result,
)
from pyagent_swarm.runtime import (
    SwarmRuntime,
    recursive_research_coordinator_handler,
    recursive_researcher_handler,
)
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore

QUESTION = "Compare approaches to recursive delegation."


def _definitions() -> tuple[AgentDefinition, AgentDefinition]:
    coordinator = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Coordinate research: spawn a researcher, wait, summarise.",
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )
    researcher = AgentDefinition.create(
        namespace="swarm",
        name="researcher",
        version="1.0.0",
        backend="native",
        instructions="Research a question, delegating one level deeper if useful.",
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )
    return coordinator, researcher


def run_recursive_research(store, limits: RunLimits | None = None):
    """Run the §23 first-increment workload against ``store``."""
    driver = MockModelDriver(
        responses=["Mock model response: delegation needs bounded depth."]
    )
    runtime = SwarmRuntime(
        store=store,
        backend=NativeBackend(driver),
        limits=limits or RunLimits(total_tokens=100_000, deadline_seconds=120),
    )
    coordinator, researcher = _definitions()
    runtime.register_definition(
        coordinator, handler=recursive_research_coordinator_handler(runtime, researcher)
    )
    runtime.register_definition(
        researcher, handler=recursive_researcher_handler(runtime, researcher)
    )
    result = runtime.run(
        workflow="recursive-research",
        input={"question": QUESTION},
        idempotency_key="conformance-001",
    )
    root = runtime.get_task(result.task_id)
    run_id = root.run_id if root is not None else ""
    return runtime, store, result, run_id


def _assert_first_increment_shape(store, run_id: str) -> None:
    """The §23 shape: root -> child -> grandchild, all succeeded."""
    tasks = store.list_tasks(run_id)
    assert len(tasks) == 3, [t.id for t in tasks]
    by_id = {t.id: t for t in tasks}
    roots = [t for t in tasks if t.parent_id is None]
    assert len(roots) == 1
    assert roots[0].state == TaskState.SUCCEEDED
    assert roots[0].depth == 0
    children = [t for t in tasks if t.parent_id == roots[0].id]
    assert len(children) == 1
    assert children[0].state == TaskState.SUCCEEDED
    assert children[0].depth == 1
    grandchildren = [t for t in tasks if t.parent_id == children[0].id]
    assert len(grandchildren) == 1
    assert grandchildren[0].state == TaskState.SUCCEEDED
    assert grandchildren[0].depth == 2
    assert all(t.id in by_id for t in tasks)
    # Every task carries the run id and the protocol.
    assert all(t.run_id == run_id for t in tasks)
    assert all(t.protocol == "research-report/v1" for t in tasks)


# ---------------------------------------------------------------------------
# Same workload, every store
# ---------------------------------------------------------------------------


def test_conformance_in_memory_store():
    _, store, result, run_id = run_recursive_research(InMemoryRunStore())
    assert result.status == TaskState.SUCCEEDED
    _assert_first_increment_shape(store, run_id)


def test_conformance_sqlite_store(tmp_path: Path):
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        _, _, result, run_id = run_recursive_research(store)
        assert result.status == TaskState.SUCCEEDED
        _assert_first_increment_shape(store, run_id)
        # Re-opening the same file sees the same run: durability.
        reopened = SqliteRunStore(tmp_path / "runs.db")
        try:
            _assert_first_increment_shape(reopened, run_id)
        finally:
            reopened.close()
    finally:
        store.close()


def test_conformance_postgres_store_matches_sqlite(tmp_path: Path):
    """Postgres and SQLite record the same shape for the same workload.

    Skipped cleanly when no live server is reachable.
    """
    pytest.importorskip("psycopg")
    from test_postgres_store import DSN

    from pyagent_swarm.postgres_store import PostgresRunStore

    try:
        pg_store = PostgresRunStore(DSN)
    except Exception as exc:
        pytest.skip(f"no live PostgreSQL server: {exc}")
    try:
        _, _, result, run_id = run_recursive_research(pg_store)
        assert result.status == TaskState.SUCCEEDED
        _assert_first_increment_shape(pg_store, run_id)
        # SQLite run of the same workload, same shape.
        sqlite_store = SqliteRunStore(tmp_path / "runs.db")
        try:
            _, _, sqlite_result, sqlite_run_id = run_recursive_research(sqlite_store)
            assert sqlite_result.status == TaskState.SUCCEEDED
            pg_tasks = pg_store.list_tasks(run_id)
            sqlite_tasks = sqlite_store.list_tasks(sqlite_run_id)
            assert len(pg_tasks) == len(sqlite_tasks) == 3
            assert sorted(t.depth for t in pg_tasks) == sorted(
                t.depth for t in sqlite_tasks
            )
            assert sorted(t.state for t in pg_tasks) == sorted(
                t.state for t in sqlite_tasks
            )
        finally:
            sqlite_store.close()
    finally:
        pg_store.close()


# ---------------------------------------------------------------------------
# Lifecycle invariants (backend-independent)
# ---------------------------------------------------------------------------


def test_conformance_terminal_task_cannot_transition():
    task = Task(id="t1", run_id="r1", state=TaskState.SUCCEEDED)
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(task, TaskState.RUNNING, fencing_token="t1")


def test_conformance_illegal_transition_rejected():
    task = Task(id="t1", run_id="r1", state=TaskState.PENDING)
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(task, TaskState.SUCCEEDED, fencing_token="t1")


def test_conformance_stale_fencing_token_cannot_commit():
    task = Task(id="t1", run_id="r1", state=TaskState.RUNNING)
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(
            task, TaskState.SUCCEEDED, fencing_token=1, current_fencing_token=2
        )


def test_conformance_version_mismatch_is_a_lost_update():
    task = Task(id="t1", run_id="r1", state=TaskState.RUNNING, state_version=3)
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(
            task, TaskState.SUCCEEDED, fencing_token="t1", expected_version=2
        )
    moved = TaskLifecycle.transition(
        task, TaskState.SUCCEEDED, fencing_token="t1", expected_version=3
    )
    assert moved.state == TaskState.SUCCEEDED
    assert moved.state_version == 4
    assert task.state_version == 3  # input task is never mutated


def test_conformance_legal_transition_increments_version():
    task = Task(id="t1", run_id="r1", state=TaskState.ADMITTED)
    moved = TaskLifecycle.transition(task, TaskState.RUNNING, fencing_token="t1")
    assert moved.state == TaskState.RUNNING
    assert moved.state_version == task.state_version + 1


# ---------------------------------------------------------------------------
# Protocol invariants
# ---------------------------------------------------------------------------


def test_conformance_research_report_requires_summary_and_sources():
    profile = research_report_v1()
    assert validate_result(profile, {"summary": "Done.", "sources": ["https://x"]}) == []
    assert validate_result(profile, {"summary": "", "sources": ["https://x"]})
    assert validate_result(profile, {"summary": "Done.", "sources": []})
    assert validate_result(profile, {"summary": "Done."})


def test_conformance_invalid_message_rejected():
    profile = research_report_v1()
    errors = validate_message(profile, "question", {"question": ""})
    assert errors  # minLength 1
    assert validate_message(profile, "question", {"question": "why?"}) == []


def test_conformance_protocol_state_machine_rejects_bad_transition():
    machine = ProtocolStateMachine(research_report_v1())
    with pytest.raises(ProtocolError):
        machine.transition("accepted", "completed")


def test_conformance_protocol_completion_needs_evidence():
    machine = ProtocolStateMachine(research_report_v1())
    state = machine.transition("accepted", "researching")
    state = machine.transition(state, "evidence_ready")
    state = machine.transition(state, "reviewing")
    with pytest.raises(ProtocolError):
        machine.transition(state, "completed", evidence={})
    done = machine.transition(
        state,
        "completed",
        evidence={"summary": "Done.", "sources": ["https://example.org"]},
    )
    assert done == "completed"


def test_conformance_invalid_output_fails_the_task():
    """A handler returning a protocol-invalid result fails, not succeeds."""
    store = InMemoryRunStore()
    runtime = SwarmRuntime(store=store, backend=NativeBackend(MockModelDriver()))
    coordinator = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Return an invalid report.",
        tools=[],
        protocols=("research-report/v1",),
    )
    runtime.register_definition(
        coordinator,
        handler=lambda context, task: {"summary": "", "sources": []},
    )
    result = runtime.run(
        workflow="bad-output",
        input={"question": QUESTION},
        idempotency_key="conformance-bad-output",
    )
    assert result.status == TaskState.FAILED
