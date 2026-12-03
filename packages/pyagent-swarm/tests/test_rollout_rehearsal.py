"""Phase 6 — staged rollout / rollback rehearsal (plan §17, §18).

A tested procedure, not a described one: against the live PostgreSQL
test database, apply migrations 001-004, verify the schema, write
sentinel data, roll back 004 with the real down-migration, prove the
data survives and the table is gone, re-apply 004, and prove the store
works again. Then rehearse the full teardown (004 -> 001) and
re-apply, proving the store is usable afterwards.

Skipped cleanly when no live server is reachable. The rehearsal
leaves the database fully migrated; a ``finally`` block re-applies
migrations even if an intermediate assertion fails.
"""

from __future__ import annotations

import pytest

from pyagent_swarm.contracts import Run, Task, TaskState, UsageReceipt, new_id
from pyagent_swarm.postgres_store import (
    MIGRATIONS,
    PostgresRunStore,
    apply_migrations,
    rollback_migration,
)

EXPECTED_TABLES = (
    "runs",
    "tasks",
    "attempts",
    "receipts",
    "effects",
    "messages",
    "checkpoints",
    "outbox",
    "reservations",
    "leases",
    "cancellations",
)


def _live_conn():
    psycopg = pytest.importorskip("psycopg")
    from test_postgres_store import DSN

    try:
        return psycopg.connect(DSN)
    except Exception as exc:
        pytest.skip(f"no live PostgreSQL server: {exc}")


def _tables(conn) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
        names = {row[0] for row in cur.fetchall()}
    conn.commit()
    return names


def _applied(conn) -> list[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT version FROM schema_migrations ORDER BY version")
        versions = [int(row[0]) for row in cur.fetchall()]
    conn.commit()
    return versions


def _applied_or_empty(conn) -> list[int]:
    """Applied versions, or [] when the teardown dropped the table itself."""
    if "schema_migrations" not in _tables(conn):
        return []
    return _applied(conn)


def test_rollout_rehearsal_migrate_verify_rollback_restore():
    conn = _live_conn()
    try:
        # --- Stage 0: establish the precondition (idempotent), then verify. ---
        apply_migrations(conn)
        assert _applied(conn) == [1, 2, 3, 4]
        assert set(EXPECTED_TABLES) <= _tables(conn)
        # Applying again is a no-op: the rehearsal is idempotent.
        assert apply_migrations(conn) == []

        # --- Stage 1: write sentinel data through the real store. ---
        from test_postgres_store import DSN

        store = PostgresRunStore(DSN)
        try:
            run_id = new_id("run")
            task_id = new_id("task")
            store.save_run(
                Run(id=run_id, tenant="tenant_1", principal="host-1")
            )
            store.save_task(
                Task(
                    id=task_id,
                    run_id=run_id,
                    tenant="tenant_1",
                    state=TaskState.SUCCEEDED,
                )
            )
            receipt_id = new_id("rcpt")
            store.save_receipt(
                UsageReceipt(
                    id=receipt_id,
                    task_id=task_id,
                    input_tokens=100,
                    output_tokens=50,
                    price_minor=0,
                )
            )
            assert store.get_run(run_id) is not None
            assert store.get_task(task_id) is not None
            assert len(store.get_receipts(task_id)) == 1

            # --- Stage 2: roll back 004 (cancellations) only. ---
            rollback_migration(conn, MIGRATIONS[3])
            assert _applied(conn) == [1, 2, 3]
            assert "cancellations" not in _tables(conn)
            # Sentinel data survives the rollback untouched.
            assert store.get_run(run_id) is not None
            assert store.get_task(task_id) is not None
            assert len(store.get_receipts(task_id)) == 1
            assert store.get_receipts(task_id)[0].input_tokens == 100

            # --- Stage 3: re-apply 004 and prove the store works again. ---
            assert apply_migrations(conn) == [4]
            assert _applied(conn) == [1, 2, 3, 4]
            assert "cancellations" in _tables(conn)
            assert store.applied_migrations() == [1, 2, 3, 4]
            # A cancellation round-trips through the restored table.
            from pyagent_swarm.cancellation import CancellationManager

            cancels = CancellationManager(store)
            cancels.request(task_id, run_id, "rehearsal", "operator-1")
            cancels.confirm(task_id, "worker-ack:worker_a:attempt_1")
            assert cancels.is_confirmed(task_id)
        finally:
            store.close()
    finally:
        # Whatever happened above, leave the database fully migrated.
        try:
            conn.rollback()
            apply_migrations(conn)
        finally:
            conn.close()


def test_rollout_rehearsal_full_teardown_and_reapply():
    """Rolling back 001 drops every Phase 3 table; re-apply restores them."""
    conn = _live_conn()
    try:
        apply_migrations(conn)
        assert _applied(conn) == [1, 2, 3, 4]
        for migration in reversed(MIGRATIONS):
            rollback_migration(conn, migration)
        assert _applied_or_empty(conn) == []
        remaining = _tables(conn) & set(EXPECTED_TABLES)
        assert remaining == set(), remaining
        applied = apply_migrations(conn)
        assert applied == [1, 2, 3, 4]
        assert set(EXPECTED_TABLES) <= _tables(conn)
        # The store is usable again on the restored schema.
        from test_postgres_store import DSN

        from pyagent_swarm.postgres_store import PostgresRunStore

        store = PostgresRunStore(DSN)
        try:
            run_id = new_id("run")
            store.save_run(
                Run(id=run_id, tenant="tenant_1", principal="host-1")
            )
            assert store.get_run(run_id) is not None
            assert store.applied_migrations() == [1, 2, 3, 4]
        finally:
            store.close()
    finally:
        try:
            conn.rollback()
            apply_migrations(conn)
        finally:
            conn.close()
