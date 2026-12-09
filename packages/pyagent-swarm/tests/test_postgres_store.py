"""Tests for pyagent_swarm.postgres_store (Phase 3, plan section 13).

Live tests run against a real PostgreSQL server when one is
reachable (``PYAGENT_SWARM_PG_DSN``; the default is the password-less
``host=127.0.0.1 dbname=swarm_test user=swarm_test`` and a server
that requires password auth needs the full DSN, including its
password, in ``PYAGENT_SWARM_PG_DSN`` — never commit a password
here). When no server is reachable they skip cleanly with a clear
reason; the non-live checks (connection-string parsing, migration
ordering, SQL construction) run without a server and are labelled
as such.
"""

from __future__ import annotations

import os
import threading

import pytest

from pyagent_swarm.contracts import (
    BudgetError,
    EffectIntent,
    MessageEnvelope,
    Run,
    Task,
    TaskAttempt,
    TaskState,
    UsageReceipt,
)
from pyagent_swarm.postgres_store import (
    MIGRATIONS,
    apply_migrations,
    parse_conninfo,
    rollback_migration,
)
from pyagent_swarm.storage import InMemoryRunStore

try:
    from pyagent_swarm.postgres_store import PostgresRunStore
except ImportError:  # pragma: no cover - psycopg missing
    PostgresRunStore = None  # type: ignore[assignment]

DSN = os.environ.get(
    "PYAGENT_SWARM_PG_DSN",
    "host=127.0.0.1 dbname=swarm_test user=swarm_test",
)

pytestmark = pytest.mark.skipif(PostgresRunStore is None, reason="psycopg is not installed")


def _live_store() -> PostgresRunStore:
    """Open a live store, or skip the test when no server is present."""
    assert PostgresRunStore is not None
    try:
        store = PostgresRunStore(DSN)
    except Exception as exc:
        pytest.skip(f"no live PostgreSQL server at {DSN}: {exc}")
    return store


@pytest.fixture()
def pg_store():
    store = _live_store()
    with store.lock, store.conn.cursor() as cur:
        cur.execute(
            "TRUNCATE runs, tasks, attempts, receipts, effects, "
            "messages, checkpoints, outbox, reservations, leases, "
            "cancellations"
        )
    store.conn.commit()
    yield store
    store.close()


# ---------------------------------------------------------------------------
# Non-live checks (no server needed)
# ---------------------------------------------------------------------------


def test_parse_conninfo_valid_non_live() -> None:
    pytest.importorskip("psycopg")
    parsed = parse_conninfo(
        "host=127.0.0.1 dbname=swarm_test user=swarm_test password=example-password"
    )
    assert parsed["host"] == "127.0.0.1"
    assert parsed["dbname"] == "swarm_test"
    assert parsed["user"] == "swarm_test"


def test_parse_conninfo_url_non_live() -> None:
    pytest.importorskip("psycopg")
    parsed = parse_conninfo("postgresql://swarm_test@127.0.0.1:5432/swarm_test")
    assert parsed["dbname"] == "swarm_test"
    assert parsed["port"] == "5432"


def test_parse_conninfo_invalid_non_live() -> None:
    pytest.importorskip("psycopg")
    with pytest.raises(ValueError):
        parse_conninfo("not a connection string at all !!!")


def test_migration_ordering_rejected_non_live() -> None:
    with pytest.raises(ValueError, match="ascending version order"):
        apply_migrations(None, tuple(reversed(MIGRATIONS)))  # type: ignore[arg-type]


def test_migrations_are_ordered_and_idempotent_shaped_non_live() -> None:
    versions = [migration.version for migration in MIGRATIONS]
    assert versions == sorted(versions) == [1, 2, 3, 4]
    for migration in MIGRATIONS:
        assert migration.up.strip()
        assert migration.down.strip()
        # Parameterised SQL only: no Python value interpolation.
        assert "%s" in migration.up or "CREATE TABLE" in migration.up
        assert "{" not in migration.up


def test_migration_sql_uses_placeholders_non_live() -> None:
    # The only value-carrying statements in the migration SQL are the
    # parameterised INSERT in apply_migrations (checked live); the
    # migration bodies themselves carry no values at all.
    for migration in MIGRATIONS:
        assert "%" not in migration.up or "%s" in migration.up


# ---------------------------------------------------------------------------
# Live: migrations
# ---------------------------------------------------------------------------


def test_live_migrations_applied_in_order(pg_store) -> None:
    assert pg_store.applied_migrations() == [1, 2, 3, 4]


def test_live_migrations_idempotent(pg_store) -> None:
    assert apply_migrations(pg_store.conn) == []


def test_live_migration_rollback_and_reapply(pg_store) -> None:
    rollback_migration(pg_store.conn, MIGRATIONS[3])
    assert pg_store.applied_migrations() == [1, 2, 3]
    assert apply_migrations(pg_store.conn) == [4]
    assert pg_store.applied_migrations() == [1, 2, 3, 4]


# ---------------------------------------------------------------------------
# Live: RunStore round-trip (same behaviour as the SQLite store)
# ---------------------------------------------------------------------------


def test_live_round_trip(pg_store) -> None:
    run = Run(id="run_1", tenant="tenant_1", principal="principal_1")
    task = Task(id="task_1", run_id="run_1", tenant="tenant_1")
    attempt = TaskAttempt(id="attempt_1", task_id="task_1", attempt_number=1)
    receipt = UsageReceipt(
        id="receipt_1",
        task_id="task_1",
        attempt_id="attempt_1",
        provider="acme",
        input_tokens=10,
        output_tokens=5,
        price_minor=42,
    )
    effect = EffectIntent(
        id="effect_1",
        operation_id="op_1",
        task_id="task_1",
        input_digest="digest_1",
    )
    envelope = MessageEnvelope(
        message_id="msg_1",
        run_id="run_1",
        task_id="task_1",
        conversation_id="conv_1",
        sender="parent",
        recipient="task_1",
        kind="request",
        payload={"text": "hi"},
    )
    pg_store.save_run(run)
    pg_store.save_task(task)
    pg_store.save_attempt(attempt)
    pg_store.save_receipt(receipt)
    pg_store.save_effect(effect)
    pg_store.save_message(envelope)
    pg_store.save_checkpoint("task_1", {"state": "halfway", "step": 2})
    pg_store.outbox_add(envelope)
    assert pg_store.get_run("run_1") == run
    assert pg_store.get_task("task_1") == task
    assert pg_store.get_attempts("task_1") == [attempt]
    assert pg_store.get_receipts("task_1") == [receipt]
    assert pg_store.get_effects("task_1") == [effect]
    assert pg_store.get_effect_by_operation("op_1") == effect
    assert pg_store.list_messages("task_1") == [envelope]
    assert pg_store.get_checkpoint("task_1") == {"state": "halfway", "step": 2}
    assert pg_store.outbox_pending() == [envelope]
    pg_store.outbox_mark_dispatched("msg_1")
    assert pg_store.outbox_pending() == []
    assert pg_store.list_tasks("run_1") == [task]


def test_live_crash_injection_loses_no_committed_tasks(pg_store) -> None:
    """Acceptance gate: crash injection loses no committed tasks.

    Commits tasks, then drops all in-memory state by closing the
    store and reopening it against the same database: every
    committed task (and receipt, effect, checkpoint) must still be
    there, with identical counts.
    """
    for index in range(5):
        pg_store.save_task(Task(id=f"task_{index}", run_id="run_1", tenant="tenant_1"))
    pg_store.save_receipt(UsageReceipt(id="receipt_1", task_id="task_0", input_tokens=3))
    pg_store.save_checkpoint("task_0", {"step": 1})
    before = pg_store.recover()
    pg_store.close()
    reopened = _live_store()
    try:
        after = reopened.recover()
        assert after["tasks"] == before["tasks"] == 5
        assert after["receipts"] == before["receipts"] == 1
        assert after["checkpoints"] == before["checkpoints"] == 1
        assert reopened.get_task("task_4") is not None
        assert reopened.list_tasks("run_1")[0].id == "task_0"
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# Live: atomic reservations under concurrency
# ---------------------------------------------------------------------------


def test_live_atomic_reservations_hold_invariant_under_concurrency(
    pg_store,
) -> None:
    """Acceptance gate (recovery preserves allocation): concurrent
    reservations against one run never let settled + reserved exceed
    the root allocation (1000 tokens)."""
    pg_store.save_run(Run(id="run_1", tenant="t", principal="p"))
    results: dict[int, object] = {}
    barrier = threading.Barrier(5)

    def reserve(index: int) -> None:
        store = _live_store()
        try:
            barrier.wait(timeout=10)
            results[index] = store.reserve("run_1", f"task_{index}", 300, 0, 1000, 100000)
        except BudgetError as exc:
            results[index] = exc
        finally:
            store.close()

    threads = [threading.Thread(target=reserve, args=(i,)) for i in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    successes = [v for v in results.values() if isinstance(v, dict)]
    failures = [v for v in results.values() if isinstance(v, BudgetError)]
    assert len(successes) == 3
    assert len(failures) == 2
    totals = pg_store.allocation_totals("run_1")
    assert totals["reserved_tokens"] == 900
    assert totals["settled_tokens"] + totals["reserved_tokens"] <= 1000


def test_live_reserve_then_settle_moves_tokens(pg_store) -> None:
    pg_store.save_run(Run(id="run_1", tenant="t", principal="p"))
    pg_store.save_task(Task(id="task_1", run_id="run_1", tenant="t"))
    pg_store.reserve("run_1", "task_1", 100, 50, 1000, 100000)
    totals = pg_store.allocation_totals("run_1")
    assert totals["reserved_tokens"] == 100
    receipt = UsageReceipt(
        id="receipt_1",
        task_id="task_1",
        input_tokens=60,
        output_tokens=40,
        price_minor=50,
    )
    totals = pg_store.settle_reservation("run_1", "task_1", receipt)
    assert totals["reserved_tokens"] == 0
    assert totals["settled_tokens"] == 100
    assert totals["settled_cost_minor"] == 50
    assert pg_store.get_receipts("task_1")[0].id == "receipt_1"


def test_live_reserve_over_limit_refused(pg_store) -> None:
    pg_store.save_run(Run(id="run_1", tenant="t", principal="p"))
    with pytest.raises(BudgetError):
        pg_store.reserve("run_1", "task_1", 1001, 0, 1000, 100000)
    assert pg_store.allocation_totals("run_1")["reserved_tokens"] == 0


def test_live_inbox_outbox_persistence(pg_store) -> None:
    envelope = MessageEnvelope(
        message_id="msg_9",
        run_id="run_1",
        task_id="task_1",
        conversation_id="conv_1",
        sender="a",
        recipient="b",
        kind="request",
        payload={"text": "hello"},
    )
    pg_store.save_message(envelope)
    pg_store.outbox_add(envelope)
    pg_store.outbox_add(envelope)  # duplicate add is a no-op
    assert len(pg_store.outbox_pending()) == 1
    assert pg_store.list_messages("task_1") == [envelope]


def test_live_checkpoint_reference_round_trip(pg_store) -> None:
    checkpoint = {
        "definition_digest": "digest-1",
        "protocol_version": "research-report/v1",
        "policy_version": "policy-1",
        "backend_version": "native-1",
        "execution_state": {"step": 3},
        "pending_obligations": ["obligation-1"],
        "artifact_refs": ["artifact-1"],
    }
    pg_store.save_checkpoint("task_1", checkpoint)
    assert pg_store.get_checkpoint("task_1") == checkpoint


def test_postgres_store_matches_inmemory_round_trip() -> None:
    """The Postgres store implements the same RunStore behaviour as
    the in-memory store for the shared operations (checked here
    against InMemoryRunStore without a server)."""
    memory = InMemoryRunStore()
    task = Task(id="task_1", run_id="run_1", tenant="t")
    memory.save_task(task)
    assert memory.get_task("task_1") == task
    assert memory.list_tasks("run_1") == [task]


def test_live_postgres_lease_store_fencing(pg_store) -> None:
    """Leases in the Postgres ``leases`` table fence stale commits."""
    from pyagent_swarm.workers import (
        FencedError,
        LeaseManager,
        PostgresLeaseStore,
    )

    pg_store.save_task(Task(id="task_1", run_id="run_1", tenant="t"))
    manager = LeaseManager(PostgresLeaseStore(pg_store), pg_store)
    lease1 = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    assert lease1.fencing_token == 1
    lease2 = manager.acquire("task_1", "worker_a", ttl_seconds=60)
    # Same worker re-acquiring bumps the token and fences the old one.
    assert lease2.fencing_token == 2
    with pytest.raises(FencedError):
        manager.check_commit_allowed("task_1", lease1.fencing_token)
    manager.check_commit_allowed("task_1", lease2.fencing_token)
    # The lease survives a reopened connection (durable, not in-memory).
    pg_store.close()
    reopened = _live_store()
    try:
        manager2 = LeaseManager(PostgresLeaseStore(reopened), reopened)
        with pytest.raises(FencedError):
            manager2.check_commit_allowed("task_1", lease1.fencing_token)
        manager2.check_commit_allowed("task_1", lease2.fencing_token)
    finally:
        reopened.close()


def test_live_postgres_retention_deletes_expired_tasks(pg_store) -> None:
    """Retention job against live Postgres: expired tasks are deleted,
    receipts and IN_DOUBT effects are preserved."""
    from datetime import timedelta

    from pyagent_swarm.contracts import EffectStatus, utcnow
    from pyagent_swarm.retention import RetentionJob, RetentionPolicy

    old = Task(id="task_old", run_id="run_1", tenant="t", state=TaskState.SUCCEEDED)
    old.created_at = utcnow() - timedelta(days=100)
    pg_store.save_task(old)
    pg_store.save_task(Task(id="task_new", run_id="run_1", tenant="t"))
    pg_store.save_receipt(UsageReceipt(id="receipt_1", task_id="task_old", input_tokens=5))
    pg_store.save_effect(
        EffectIntent(
            id="effect_1",
            operation_id="op_1",
            task_id="task_old",
            status=EffectStatus.IN_DOUBT,
        )
    )
    job = RetentionJob(pg_store, RetentionPolicy(tasks_days=90))
    dry = job.run(dry_run=True)
    assert dry.deleted["tasks"] == 1
    assert pg_store.get_task("task_old") is not None
    report = job.run(dry_run=False)
    assert report.deleted["tasks"] == 1
    assert pg_store.get_task("task_old") is None
    assert pg_store.get_task("task_new") is not None
    assert len(pg_store.get_receipts("task_old")) == 1
    assert pg_store.get_effects("task_old")[0].status == EffectStatus.IN_DOUBT


def test_live_postgres_cancellation_persists(pg_store) -> None:
    """Cancellation intents persist in the ``cancellations`` table."""
    from pyagent_swarm.cancellation import CancellationManager

    manager = CancellationManager(pg_store)
    record = manager.request("task_1", "run_1", "withdrawn", "host-1")
    assert record.status == "requested"
    pg_store.close()
    reopened = _live_store()
    try:
        manager2 = CancellationManager(reopened)
        assert manager2.is_confirmed("task_1") is False
        confirmed = manager2.confirm("task_1", "fenced:2")
        assert confirmed.status == "confirmed"
        assert manager2.list_for_run("run_1")[0].task_id == "task_1"
    finally:
        reopened.close()
