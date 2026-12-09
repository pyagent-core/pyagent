"""Tests for pyagent_swarm.workers and cancellation (Phase 3).

Acceptance-gate tests (plan section 17, Phase 3):

- crash injection loses no committed tasks (simulate a crash
  mid-run by dropping in-memory state and reopening the store);
- old attempt cannot commit after lease replacement (fencing);
- recovery preserves allocation;
- cancellation is confirmed only after managed termination.
"""

from __future__ import annotations

import random
from datetime import timedelta

import pytest

from pyagent_swarm.cancellation import (
    CancellationManager,
    CancellationStatus,
    UnconfirmedCancellationError,
)
from pyagent_swarm.contracts import (
    AttemptState,
    Run,
    RunLimits,
    SwarmError,
    Task,
    TaskAttempt,
    TaskState,
    UsageReceipt,
    utcnow,
)
from pyagent_swarm.retention import RetentionJob, RetentionPolicy
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore
from pyagent_swarm.workers import (
    FencedError,
    InMemoryLeaseStore,
    LeaseManager,
    RetryPolicy,
)


def _manager(store=None):
    store = store or InMemoryRunStore()
    return LeaseManager(InMemoryLeaseStore(), store), store


def _task(task_id="task_1", run_id="run_1", state=TaskState.RUNNING):
    return Task(id=task_id, run_id=run_id, tenant="t", state=state)


# ---------------------------------------------------------------------------
# Leasing / fencing
# ---------------------------------------------------------------------------


def test_acquire_renew_release() -> None:
    manager, _ = _manager()
    lease = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    assert lease.fencing_token == 1
    renewed = manager.renew(lease, ttl_seconds=120)
    assert renewed.fencing_token == 1
    assert renewed.expires_at > lease.expires_at
    manager.release(renewed)
    lease2 = manager.acquire("task_1", "worker_b", ttl_seconds=60)
    assert lease2.fencing_token == 2


def test_acquire_blocked_while_held_by_another_worker() -> None:
    manager, _ = _manager()
    manager.acquire("task_1", "worker_a", ttl_seconds=60)
    with pytest.raises(SwarmError, match="leased to worker worker_a"):
        manager.acquire("task_1", "worker_b", ttl_seconds=60)


def test_old_attempt_cannot_commit_after_lease_replacement() -> None:
    """Acceptance gate: old attempts cannot commit after lease replacement."""
    manager, store = _manager()
    store.save_task(_task())
    lease1 = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    attempt = TaskAttempt(
        id="attempt_1",
        task_id="task_1",
        attempt_number=1,
        lease_token=lease1.lease_token,
        fencing_token=str(lease1.fencing_token),
        state=AttemptState.RUNNING,
    )
    store.save_attempt(attempt)
    # Lease expires; a new worker takes over and bumps the token.
    manager.expire_stale(now=utcnow() + timedelta(seconds=61))
    lease2 = manager.acquire("task_1", "worker_b", ttl_seconds=60)
    assert lease2.fencing_token == 2
    assert store.get_attempts("task_1")[0].state == AttemptState.FENCED
    # The old worker's commit is rejected and the attempt stays fenced.
    with pytest.raises(FencedError):
        manager.commit_attempt(attempt, "succeeded", lease1.fencing_token)
    assert store.get_attempts("task_1")[0].state == AttemptState.FENCED
    # The new worker's commit succeeds.
    attempt2 = TaskAttempt(
        id="attempt_2",
        task_id="task_1",
        attempt_number=2,
        lease_token=lease2.lease_token,
        fencing_token=str(lease2.fencing_token),
        state=AttemptState.RUNNING,
    )
    committed = manager.commit_attempt(attempt2, "succeeded", lease2.fencing_token)
    assert committed.state == AttemptState.SUCCEEDED


def test_renew_with_stale_token_fenced() -> None:
    manager, _ = _manager()
    lease1 = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    manager.expire_stale(now=utcnow() + timedelta(seconds=61))
    manager.acquire("task_1", "worker_b", ttl_seconds=60)
    with pytest.raises(FencedError):
        manager.renew(lease1, ttl_seconds=60)


def test_release_with_stale_token_is_noop() -> None:
    manager, _ = _manager()
    lease1 = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    manager.expire_stale(now=utcnow() + timedelta(seconds=61))
    lease2 = manager.acquire("task_1", "worker_b", ttl_seconds=60)
    manager.release(lease1)  # must not release worker_b's lease
    manager.check_commit_allowed("task_1", lease2.fencing_token)


def test_expire_stale_marks_attempts_fenced() -> None:
    manager, store = _manager()
    store.save_task(_task())
    lease = manager.acquire("task_1", "worker_a", ttl_seconds=10)
    store.save_attempt(
        TaskAttempt(
            id="attempt_1",
            task_id="task_1",
            attempt_number=1,
            lease_token=lease.lease_token,
            fencing_token=str(lease.fencing_token),
            state=AttemptState.RUNNING,
        )
    )
    expired = manager.expire_stale(now=utcnow() + timedelta(seconds=11))
    assert [item.task_id for item in expired] == ["task_1"]
    assert store.get_attempts("task_1")[0].state == AttemptState.FENCED


# ---------------------------------------------------------------------------
# Restart recovery / crash injection
# ---------------------------------------------------------------------------


def test_crash_injection_loses_no_committed_tasks(tmp_path) -> None:
    """Acceptance gate: crash injection loses no committed tasks.

    Commits tasks to a SQLite store, then simulates a crash by
    dropping the in-memory store object and reopening the same
    file: every committed task must still be there.
    """
    path = tmp_path / "runs.db"
    store = SqliteRunStore(path)
    store.save_run(Run(id="run_1", tenant="t", principal="p"))
    for index in range(4):
        store.save_task(_task(f"task_{index}"))
    before = store.recover()
    store.close()
    del store  # crash: all in-memory state is gone
    reopened = SqliteRunStore(path)
    try:
        after = reopened.recover()
        assert after["tasks"] == before["tasks"] == 4
        assert reopened.get_task("task_3") is not None
        assert [t.id for t in reopened.list_tasks("run_1")] == [
            "task_0",
            "task_1",
            "task_2",
            "task_3",
        ]
    finally:
        reopened.close()


def test_recovery_preserves_allocation() -> None:
    """Acceptance gate: recovery preserves allocation.

    A crashed worker held two tasks; after recovery the run's
    settled + reserved totals are unchanged and still within the
    root limits, and the non-terminal task is resumable.
    """
    manager, store = _manager()
    store.save_run(Run(id="run_1", tenant="t", principal="p"))
    store.save_task(_task("task_1"))
    store.save_task(_task("task_2", state=TaskState.SUCCEEDED))
    lease1 = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    lease2 = manager.acquire("task_2", "worker_a", ttl_seconds=60)
    assert lease1.fencing_token == 1 and lease2.fencing_token == 1
    before = manager._allocation_totals("run_1")
    report = manager.recover_worker("worker_a", "run_1")
    assert report.resumed_task_ids == ["task_1"]
    assert report.fenced_task_ids == ["task_2"]
    assert report.in_doubt_task_ids == []
    assert report.allocation == before
    manager.check_allocation("run_1", RunLimits(total_tokens=100000))


def test_recovery_marks_unknown_task_in_doubt() -> None:
    manager, _store = _manager()
    manager.acquire("task_missing", "worker_a", ttl_seconds=60)
    report = manager.recover_worker("worker_a", "run_1")
    assert report.in_doubt_task_ids == ["task_missing"]


# ---------------------------------------------------------------------------
# Bounded retries
# ---------------------------------------------------------------------------


def test_retry_backoff_is_exponential_with_jitter_and_capped() -> None:
    policy = RetryPolicy(
        max_attempts=4,
        base_delay_seconds=1.0,
        max_delay_seconds=5.0,
        jitter_fraction=0.25,
    )
    rng = random.Random(42)
    delays = [policy.next_delay_seconds(n, rng=rng) for n in (1, 2, 3, 4)]
    assert 1.0 <= delays[0] <= 1.25
    assert 2.0 <= delays[1] <= 2.5
    assert 4.0 <= delays[2] <= 5.0
    assert 5.0 <= delays[3] <= 6.25  # capped at max_delay + jitter
    with pytest.raises(ValueError):
        policy.next_delay_seconds(0)


def test_retry_refused_at_max_attempts_and_over_budget() -> None:
    policy = RetryPolicy(max_attempts=3)
    limits = RunLimits(total_tokens=1000, max_attempts_per_task=2)
    assert policy.should_retry(1, run_limits=limits) is True
    assert policy.should_retry(2, run_limits=limits) is False
    assert policy.should_retry(3) is False
    assert (
        policy.should_retry(
            1,
            run_limits=limits,
            settled_plus_reserved_tokens=950,
            retry_tokens=100,
        )
        is False
    )
    assert (
        policy.should_retry(
            1,
            run_limits=limits,
            settled_plus_reserved_tokens=900,
            retry_tokens=100,
        )
        is True
    )


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def test_reconcile_agreeing_state() -> None:
    manager, store = _manager()
    store.save_task(_task(state=TaskState.SUCCEEDED))
    report = manager.reconcile({"task_1": TaskState.SUCCEEDED})
    assert report.reconciled_task_ids == ["task_1"]
    assert report.in_doubt_task_ids == []


def test_reconcile_worker_success_with_current_token_applies() -> None:
    manager, store = _manager()
    store.save_task(_task())
    lease = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    report = manager.reconcile(
        {"task_1": TaskState.SUCCEEDED},
        worker_fencing={"task_1": lease.fencing_token},
    )
    assert report.reconciled_task_ids == ["task_1"]
    assert store.get_task("task_1").state == TaskState.SUCCEEDED


def test_reconcile_worker_success_with_stale_token_is_in_doubt() -> None:
    manager, store = _manager()
    store.save_task(_task())
    lease = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    manager.expire_stale(now=utcnow() + timedelta(seconds=61))
    manager.acquire("task_1", "worker_b", ttl_seconds=60)
    report = manager.reconcile(
        {"task_1": TaskState.SUCCEEDED},
        worker_fencing={"task_1": lease.fencing_token},
    )
    assert report.in_doubt_task_ids == ["task_1"]
    assert store.get_task("task_1").state == TaskState.RUNNING


def test_reconcile_unknown_task_is_in_doubt() -> None:
    manager, _ = _manager()
    report = manager.reconcile({"task_ghost": TaskState.SUCCEEDED})
    assert report.in_doubt_task_ids == ["task_ghost"]


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


def test_cancellation_confirmed_only_after_managed_termination() -> None:
    """Acceptance gate: cancellation is confirmed only after managed
    termination is established (worker acknowledgement here)."""
    store = InMemoryRunStore()
    store.save_run(Run(id="run_1", tenant="t", principal="p"))
    task = _task()
    store.save_task(task)
    manager = CancellationManager(store)
    record = manager.request("task_1", "run_1", "request withdrawn", "host-1")
    assert record.status == CancellationStatus.REQUESTED
    assert manager.is_confirmed("task_1") is False
    # Confirming without a proof is refused.
    with pytest.raises(UnconfirmedCancellationError):
        manager.confirm("task_1", "")
    assert manager.is_confirmed("task_1") is False
    manager.propagate("task_1", task)
    assert store.get_task("task_1").state == TaskState.CANCELLED
    assert manager.is_confirmed("task_1") is False
    confirmed = manager.confirm("task_1", "worker-ack:worker_a:attempt_1")
    assert confirmed.status == CancellationStatus.CONFIRMED
    assert confirmed.termination_proof == "worker-ack:worker_a:attempt_1"
    assert confirmed.confirmed_at is not None
    assert manager.is_confirmed("task_1") is True


def test_cancellation_uncertain_when_termination_unestablished() -> None:
    manager = CancellationManager(InMemoryRunStore())
    manager.request("task_1", "run_1", "timeout", "host-1")
    record = manager.mark_uncertain("task_1", "worker silent after 60s")
    assert record.status == CancellationStatus.UNCERTAIN
    assert manager.is_confirmed("task_1") is False


def test_cancellation_request_is_idempotent() -> None:
    manager = CancellationManager(InMemoryRunStore())
    first = manager.request("task_1", "run_1", "reason one", "host-1")
    second = manager.request("task_1", "run_1", "reason two", "host-2")
    assert second.reason == "reason one"
    assert second.requested_by == "host-1"
    assert first.requested_at == second.requested_at


def test_cancellation_fencing_proof_confirms() -> None:
    manager = CancellationManager(InMemoryRunStore())
    manager.request("task_1", "run_1", "stale worker", "host-1")
    confirmed = manager.confirm("task_1", "fenced:2")
    assert confirmed.status == CancellationStatus.CONFIRMED


# ---------------------------------------------------------------------------
# Retention job
# ---------------------------------------------------------------------------


def test_retention_job_deletes_expired_tasks_and_preserves_receipts() -> None:
    store = InMemoryRunStore()
    old = _task("task_old", state=TaskState.SUCCEEDED)
    old.created_at = utcnow() - timedelta(days=100)
    store.save_task(old)
    store.save_task(_task("task_new"))
    store.save_receipt(UsageReceipt(id="receipt_old", task_id="task_old", input_tokens=5))
    job = RetentionJob(store, RetentionPolicy(tasks_days=90))
    dry = job.run(dry_run=True)
    assert dry.deleted["tasks"] == 1
    assert store.get_task("task_old") is not None  # dry run deletes nothing
    report = job.run(dry_run=False)
    assert report.deleted["tasks"] == 1
    assert store.get_task("task_old") is None
    assert store.get_task("task_new") is not None
    assert len(store.get_receipts("task_old")) == 1  # receipts preserved
    assert report.total_deleted == 1


def test_retention_job_keeps_in_doubt_effects() -> None:
    from pyagent_swarm.contracts import EffectIntent, EffectStatus

    store = InMemoryRunStore()
    old = _task("task_old", state=TaskState.SUCCEEDED)
    old.created_at = utcnow() - timedelta(days=100)
    store.save_task(old)
    store.save_effect(
        EffectIntent(
            id="effect_1",
            operation_id="op_1",
            task_id="task_old",
            status=EffectStatus.IN_DOUBT,
        )
    )
    job = RetentionJob(store, RetentionPolicy(tasks_days=90))
    job.run(dry_run=False)
    assert store.get_task("task_old") is None
    assert store.get_effects("task_old")[0].status == EffectStatus.IN_DOUBT
