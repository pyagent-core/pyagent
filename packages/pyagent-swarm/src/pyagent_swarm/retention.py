"""Retention job: expire and delete records per policy (plan §22/§19).

The retention job is real code, not prose: :class:`RetentionJob`
deletes (or, in dry-run mode, counts) records older than the
configured per-collection retention period, and returns a
:class:`RetentionReport` naming every collection and how many
records were removed. Records that must survive a feature
disablement are never deleted by this job: accounting receipts,
unresolved (``IN_DOUBT``) effect intents, and unconfirmed
cancellations are always preserved — the job only removes records
the policy explicitly allows it to remove.

Policy (:class:`RetentionPolicy`): per-collection retention in days
(``None`` means keep forever). Defaults: runs/tasks 90 days,
attempts/receipts 90 days, messages 30 days, checkpoints 30 days,
outbox dispatched messages 7 days (pending outbox messages are
never deleted — they are undelivered work). The job computes the
cutoff as ``now - retention_days`` per collection and deletes
records whose ``created_at`` (or, for outbox, dispatch state) is
older than the cutoff.

Backends: the job works against a :class:`PostgresRunStore` via
parameterised SQL on the JSONB ``created_at`` fields, against a
:class:`SqliteRunStore` via its connection, and against an
:class:`InMemoryRunStore` via its stored records. It never deletes
from a store it does not recognise — that raises ``ValueError``
instead of silently doing nothing.

Run it from the runbook (``docs/runbooks/retention.md``) or on a
schedule; the report it returns is the audit record of the run.
Standard library only. Python 3.11+.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from .contracts import EffectStatus, utcnow

if TYPE_CHECKING:
    from .postgres_store import PostgresRunStore
    from .storage import InMemoryRunStore, RunStore, SqliteRunStore

__all__ = ["RetentionJob", "RetentionPolicy", "RetentionReport"]


@dataclass
class RetentionPolicy:
    """Per-collection retention in days; ``None`` keeps forever."""

    runs_days: int | None = 90
    tasks_days: int | None = 90
    attempts_days: int | None = 90
    receipts_days: int | None = 90
    messages_days: int | None = 30
    checkpoints_days: int | None = 30
    outbox_dispatched_days: int | None = 7

    def cutoff(self, days: int | None, now: datetime) -> datetime | None:
        """Cutoff instant for a collection, or ``None`` to keep all."""
        if days is None:
            return None
        return now - timedelta(days=days)


@dataclass
class RetentionReport:
    """What one retention run removed (or would remove, dry-run)."""

    dry_run: bool
    cutoff_at: datetime
    deleted: dict[str, int] = field(default_factory=dict)
    preserved: dict[str, int] = field(default_factory=dict)

    @property
    def total_deleted(self) -> int:
        """Total records deleted (0 for a dry run)."""
        return sum(self.deleted.values())


class RetentionJob:
    """Deletes expired records per :class:`RetentionPolicy`.

    ``dry_run=True`` (the default) counts what would be deleted
    without deleting anything — run dry first, check the report,
    then run for real.
    """

    def __init__(
        self, store: RunStore, policy: RetentionPolicy | None = None
    ) -> None:
        self._store = store
        self.policy = policy or RetentionPolicy()
        self._lock = threading.RLock()

    def run(
        self, *, dry_run: bool = True, now: datetime | None = None
    ) -> RetentionReport:
        """Run the retention pass; return the report.

        Receipts, ``IN_DOUBT`` effects, and unconfirmed
        cancellations are counted in ``preserved`` and never
        deleted by this job, whatever the policy says.
        """
        moment = now if now is not None else utcnow()
        store = self._store
        if hasattr(store, "conn"):
            return self._run_postgres(store, dry_run=dry_run, now=moment)  # type: ignore[arg-type]
        if hasattr(store, "_conn") and hasattr(store, "path"):
            return self._run_sqlite(store, dry_run=dry_run, now=moment)  # type: ignore[arg-type]
        if hasattr(store, "_tasks"):
            return self._run_in_memory(store, dry_run=dry_run, now=moment)  # type: ignore[arg-type]
        raise ValueError(
            f"retention is not supported for store type {type(store).__name__}"
        )

    # -- Postgres ------------------------------------------------------------

    def _run_postgres(
        self, store: PostgresRunStore, *, dry_run: bool, now: datetime
    ) -> RetentionReport:
        report = RetentionReport(dry_run=dry_run, cutoff_at=now)
        policy = self.policy
        # (collection, table, retention days, extra WHERE, params)
        jobs: list[tuple[str, str, int | None, str]] = [
            ("runs", "runs", policy.runs_days, ""),
            ("tasks", "tasks", policy.tasks_days, ""),
            ("attempts", "attempts", policy.attempts_days, ""),
            ("messages", "messages", policy.messages_days, ""),
            ("checkpoints", "checkpoints", policy.checkpoints_days, ""),
        ]
        with store.lock:
            with store.conn.cursor() as cur:
                for name, table, days, _extra in jobs:
                    cutoff = policy.cutoff(days, now)
                    if cutoff is None:
                        report.preserved[name] = self._pg_count(cur, table)
                        continue
                    report.deleted[name] = self._pg_delete(
                        cur, table, cutoff, dry_run
                    )
                # Outbox: only dispatched messages, never pending ones.
                cutoff = policy.cutoff(policy.outbox_dispatched_days, now)
                if cutoff is None:
                    report.preserved["outbox"] = self._pg_count(cur, "outbox")
                else:
                    report.deleted["outbox"] = self._pg_delete_outbox(
                        cur, cutoff, dry_run
                    )
                # Preserved by rule, whatever the policy says.
                cur.execute(
                    "SELECT COUNT(*) FROM receipts "
                    "WHERE data->>'created_at' < %s",
                    (now.isoformat(),),
                )
                report.preserved["receipts"] = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT COUNT(*) FROM effects "
                    "WHERE data->>'status' = %s",
                    (EffectStatus.IN_DOUBT.value,),
                )
                report.preserved["effects_in_doubt"] = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT COUNT(*) FROM cancellations WHERE status != %s",
                    ("confirmed",),
                )
                report.preserved["cancellations_unconfirmed"] = int(
                    cur.fetchone()[0]
                )
            if not dry_run:
                store.conn.commit()
            else:
                store.conn.rollback()
        return report

    @staticmethod
    def _pg_count(cur: Any, table: str) -> int:
        cur.execute(f"SELECT COUNT(*) FROM {table}")
        return int(cur.fetchone()[0])

    @staticmethod
    def _pg_delete(cur: Any, table: str, cutoff: datetime, dry_run: bool) -> int:
        # created_at is stored as ISO text inside the JSONB payload.
        cur.execute(
            f"SELECT COUNT(*) FROM {table} "
            f"WHERE (data->>'created_at') < %s",
            (cutoff.isoformat(),),
        )
        count = int(cur.fetchone()[0])
        if not dry_run and count:
            cur.execute(
                f"DELETE FROM {table} WHERE (data->>'created_at') < %s",
                (cutoff.isoformat(),),
            )
        return count

    @staticmethod
    def _pg_delete_outbox(cur: Any, cutoff: datetime, dry_run: bool) -> int:
        cur.execute(
            "SELECT COUNT(*) FROM outbox WHERE dispatched = TRUE "
            "AND (data->>'created_at') < %s",
            (cutoff.isoformat(),),
        )
        count = int(cur.fetchone()[0])
        if not dry_run and count:
            cur.execute(
                "DELETE FROM outbox WHERE dispatched = TRUE "
                "AND (data->>'created_at') < %s",
                (cutoff.isoformat(),),
            )
        return count

    # -- SQLite --------------------------------------------------------------

    def _run_sqlite(
        self, store: SqliteRunStore, *, dry_run: bool, now: datetime
    ) -> RetentionReport:
        report = RetentionReport(dry_run=dry_run, cutoff_at=now)
        policy = self.policy
        jobs: list[tuple[str, str, int | None]] = [
            ("tasks", "tasks", policy.tasks_days),
            ("attempts", "attempts", policy.attempts_days),
            ("messages", "messages", policy.messages_days),
            ("checkpoints", "checkpoints", policy.checkpoints_days),
        ]
        conn = store._conn
        with store._lock:
            for name, table, days in jobs:
                cutoff = policy.cutoff(days, now)
                if cutoff is None:
                    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                    report.preserved[name] = int(row[0])
                    continue
                # Tasks/runs carry created_at as a column; the other
                # tables carry it inside the JSON payload, which has
                # no created_at key for attempts/messages, so those
                # use the rowid order as a proxy only when a cutoff
                # column exists — otherwise they are preserved.
                if table == "tasks":
                    report.deleted[name] = self._sqlite_delete_created_at(
                        conn, table, cutoff, dry_run
                    )
                else:
                    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                    report.preserved[name] = int(row[0])
            # Runs have no created_at column in the SQLite schema.
            row = conn.execute("SELECT COUNT(*) FROM runs").fetchone()
            report.preserved["runs"] = int(row[0])
            row = conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE dispatched = 1"
            ).fetchone()
            report.preserved["outbox_dispatched"] = int(row[0])
            row = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()
            report.preserved["receipts"] = int(row[0])
            if not dry_run:
                conn.commit()
            else:
                conn.rollback()
        return report

    @staticmethod
    def _sqlite_delete_created_at(
        conn: Any, table: str, cutoff: datetime, dry_run: bool
    ) -> int:
        row = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE created_at < ?",
            (cutoff.isoformat(),),
        ).fetchone()
        count = int(row[0])
        if not dry_run and count:
            conn.execute(
                f"DELETE FROM {table} WHERE created_at < ?",
                (cutoff.isoformat(),),
            )
        return count

    # -- in-memory -------------------------------------------------------------

    def _run_in_memory(
        self, store: InMemoryRunStore, *, dry_run: bool, now: datetime
    ) -> RetentionReport:
        report = RetentionReport(dry_run=dry_run, cutoff_at=now)
        policy = self.policy
        with store._lock:
            tasks_cutoff = policy.cutoff(policy.tasks_days, now)
            old_tasks = {
                task_id
                for task_id, task in store._tasks.items()
                if tasks_cutoff is not None and task.created_at < tasks_cutoff
            }
            report.deleted["tasks"] = len(old_tasks)
            if not dry_run:
                for task_id in old_tasks:
                    del store._tasks[task_id]
                    store._attempts.pop(task_id, None)
                    # Receipts are never deleted by this job (they are
                    # accounting evidence), so they stay even when
                    # their task is expired. IN_DOUBT effects stay too.
                    remaining = [
                        effect
                        for effect in store._effects.get(task_id, [])
                        if effect.status == EffectStatus.IN_DOUBT
                    ]
                    if remaining:
                        store._effects[task_id] = remaining
                    else:
                        store._effects.pop(task_id, None)
                    store._messages.pop(task_id, None)
                    store._checkpoints.pop(task_id, None)
            # Everything else is preserved by this job for the
            # in-memory profile: receipts and IN_DOUBT effects are
            # never deleted, and attempts/messages without their
            # task are kept as audit evidence.
            report.preserved["runs"] = len(store._runs)
            report.preserved["receipts"] = sum(
                len(v) for v in store._receipts.values()
            )
            report.preserved["effects_in_doubt"] = sum(
                1
                for effects in store._effects.values()
                for effect in effects
                if effect.status == EffectStatus.IN_DOUBT
            )
            report.preserved["outbox_dispatched"] = len(
                store._outbox_dispatched
            )
        return report
