"""Phase 6 evaluation — fault-injection suite (plan §17).

Goes beyond Phase 3's fault tests: crash injection with a live
runtime (abandon mid-run, recover from the store), lease expiry and
fencing across a worker replacement, and duplicate delivery / duplicate
spawn / duplicate run injection.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

from dataclasses import replace
from datetime import timedelta

import pytest
from test_evaluation_conformance import run_recursive_research

from pyagent_swarm.contracts import (
    IdempotencyConflict,
    Run,
    RunLimits,
    Task,
    TaskState,
)
from pyagent_swarm.effects import EffectInDoubtError
from pyagent_swarm.messaging import MailboxRouter, MessageEnvelope
from pyagent_swarm.runtime import SwarmRuntime, utcnow
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore
from pyagent_swarm.workers import (
    FencedError,
    InMemoryLeaseStore,
    LeaseManager,
)


def _run_and_task(store) -> tuple[Run, Task]:
    run = Run(id="run_fault_1", tenant="tenant_1", principal="host-1")
    task = Task(
        id="task_fault_1",
        run_id=run.id,
        tenant="tenant_1",
        state=TaskState.RUNNING,
    )
    store.save_run(run)
    store.save_task(task)
    return run, task


# ---------------------------------------------------------------------------
# Crash injection: abandon the runtime, recover from the store
# ---------------------------------------------------------------------------


def test_fault_crash_loses_no_committed_tasks(tmp_path: Path):
    """A runtime abandoned mid-run leaves every committed task in the store."""
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        _, _, result, run_id = run_recursive_research(store)
        assert result.status == TaskState.SUCCEEDED
        before = store.recover()
        assert before["runs"] == 1
        assert before["tasks"] == 3
        assert before["receipts"] == 3  # one receipt per task
    finally:
        store.close()
    # "Crash": the runtime object is gone; the process restarts and
    # reopens the same file. No recovery step is needed for the store
    # itself — the counts must be identical.
    reopened = SqliteRunStore(tmp_path / "runs.db")
    try:
        after = reopened.recover()
        assert after == before
        tasks = reopened.list_tasks(run_id)
        assert len(tasks) == 3
        assert all(t.state == TaskState.SUCCEEDED for t in tasks)
    finally:
        reopened.close()


def test_fault_crash_recovery_fences_old_attempts_and_preserves_budget():
    """recover_worker expires the crashed worker's leases and the allocation survives."""
    store = InMemoryRunStore()
    run, task = _run_and_task(store)
    leases = InMemoryLeaseStore()
    manager = LeaseManager(leases, store)
    lease = manager.acquire(task.id, "worker_a", ttl_seconds=60)
    assert lease.fencing_token == 1
    # Crash: worker_a never renews, never releases. A new manager for
    # the replacement worker recovers from the same store.
    report = manager.recover_worker("worker_a", run.id)
    assert task.id in report.resumed_task_ids
    assert report.fenced_task_ids == []
    # Allocation totals are unchanged by the crash.
    manager.check_allocation(run.id, RunLimits(total_tokens=100_000))
    assert report.allocation["settled_tokens"] == 0
    assert report.allocation["reserved_tokens"] == 0


def test_fault_lease_expiry_replacement_fences_old_token():
    """After expiry, a replacement lease has a higher fencing token.

    The old token can no longer commit.
    """
    store = InMemoryRunStore()
    _, task = _run_and_task(store)
    leases = InMemoryLeaseStore()
    manager = LeaseManager(leases, store)
    first = manager.acquire(task.id, "worker_a", ttl_seconds=60)
    assert first.fencing_token == 1
    # Time passes: the lease expires.
    expired = manager.expire_stale(now=utcnow() + timedelta(seconds=61))
    assert [lease.task_id for lease in expired] == [task.id]
    second = manager.acquire(task.id, "worker_b", ttl_seconds=60)
    assert second.fencing_token == 2
    # The old worker's token can no longer commit.
    with pytest.raises(FencedError):
        manager.check_commit_allowed(task.id, first.fencing_token)
    # The replacement token is allowed.
    manager.check_commit_allowed(task.id, second.fencing_token)


def test_fault_lease_renewal_by_wrong_worker_refused():
    store = InMemoryRunStore()
    _, task = _run_and_task(store)
    manager = LeaseManager(InMemoryLeaseStore(), store)
    lease = manager.acquire(task.id, "worker_a", ttl_seconds=60)
    forged = replace(lease, worker_id="worker_b")
    with pytest.raises(FencedError):
        manager.renew(forged, ttl_seconds=60)


# ---------------------------------------------------------------------------
# Duplicate delivery / duplicate spawn / duplicate run
# ---------------------------------------------------------------------------


def test_fault_exact_duplicate_message_dropped_once():
    router = MailboxRouter()
    router.register_task("root")
    router.register_task("child", parent_id="root")
    envelope = MessageEnvelope(
        message_id="msg_dup_1",
        run_id="run_1",
        task_id="child",
        sender="root",
        recipient="child",
        kind="request",
        payload={"text": "hi"},
    )
    router.send(envelope)
    router.send(envelope)  # exact duplicate: silently dropped
    assert router.mailbox_for("child").count() == 1
    assert len(router.outbox.pending()) == 1


def test_fault_same_message_id_different_payload_is_conflict():
    router = MailboxRouter()
    router.register_task("root")
    router.register_task("child", parent_id="root")
    first = MessageEnvelope(
        message_id="msg_dup_2",
        run_id="run_1",
        task_id="child",
        sender="root",
        recipient="child",
        kind="request",
        payload={"text": "hi"},
    )
    second = MessageEnvelope(
        message_id="msg_dup_2",
        run_id="run_1",
        task_id="child",
        sender="root",
        recipient="child",
        kind="request",
        payload={"text": "different"},
    )
    router.send(first)
    with pytest.raises(IdempotencyConflict):
        router.send(second)
    assert router.mailbox_for("child").count() == 1


def test_fault_duplicate_spawn_key_returns_same_handle():
    from test_evaluation_conformance import _definitions

    runtime = SwarmRuntime(store=InMemoryRunStore())
    coordinator, researcher = _definitions()
    from pyagent_swarm.contracts import TaskSpec
    from pyagent_swarm.runtime import (
        recursive_research_coordinator_handler,
        recursive_researcher_handler,
    )

    runtime.register_definition(
        coordinator, handler=recursive_research_coordinator_handler(runtime, researcher)
    )
    runtime.register_definition(
        researcher, handler=recursive_researcher_handler(runtime, researcher)
    )
    run = runtime.create_run({"question": "q"}, idempotency_key="fault-dup-run")
    root = runtime.get_task(run.root_task_id) if run.root_task_id else None
    assert root is not None
    session = runtime.session_for(root)
    spec = TaskSpec(input={"question": "q"}, protocol="research-report/v1")
    first = session.spawn(researcher, spec, idempotency_key="dup-spawn-1")
    second = session.spawn(researcher, spec, idempotency_key="dup-spawn-1")
    assert first.task_id == second.task_id
    # Same key, different input: a conflict, not a second child.
    other = TaskSpec(input={"question": "different"}, protocol="research-report/v1")
    with pytest.raises(IdempotencyConflict):
        session.spawn(researcher, other, idempotency_key="dup-spawn-1")
    # The researcher runs asynchronously (spawn_child dispatches to the
    # worker pool and returns immediately), so wait for it to finish
    # before counting tasks. Its handler spawns the grandchild and waits
    # for it, so completion guarantees all three tasks exist.
    results = runtime.wait([first], mode="all", timeout=60)
    assert results[0].status == TaskState.SUCCEEDED
    # Root + the one researcher + the researcher's own grandchild: the
    # duplicate spawn created no second researcher.
    assert len(runtime.store.list_tasks(run.id)) == 3


def test_fault_duplicate_run_key_returns_same_run():
    runtime = SwarmRuntime(store=InMemoryRunStore())
    first = runtime.create_run({"question": "q"}, idempotency_key="fault-dup-run-2")
    second = runtime.create_run({"question": "q"}, idempotency_key="fault-dup-run-2")
    assert first.id == second.id
    assert len(runtime.store.list_runs()) == 1


def test_fault_duplicate_effect_dispatch_refused():
    """A second dispatch of the same operation is refused, never repeated."""
    from pyagent_swarm.contracts import EffectIntent
    from pyagent_swarm.effects import EffectTracker

    store = InMemoryRunStore()
    _, task = _run_and_task(store)
    tracker = EffectTracker(store)
    tracker.register("op_dup_1", task.id, {"amount": 10}, "https://pay.example")
    calls = {"count": 0}

    def dispatch(intent: EffectIntent) -> str:
        calls["count"] += 1
        return "receipt-1"

    tracker.dispatch("op_dup_1", dispatch)
    assert calls["count"] == 1
    with pytest.raises(EffectInDoubtError):
        tracker.dispatch("op_dup_1", dispatch)
    assert calls["count"] == 1  # destination was called exactly once
