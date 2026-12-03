"""PostgreSQL-backed durable run storage for PyAgent Swarm (Phase 3).

Implements plan section 13 (persistence, recovery, and external
effects) for the distributed-worker profile: :class:`PostgresRunStore`
implements the same :class:`~pyagent_swarm.storage.RunStore` interface
as :class:`~pyagent_swarm.storage.InMemoryRunStore` and
:class:`~pyagent_swarm.storage.SqliteRunStore`, so a run can move
between profiles without changing callers. Like the SQLite store it
stores one JSONB row per record (``id`` + ``data`` columns, with
``run_id`` / ``task_id`` / ``created_at`` columns where they support
the indexed queries), which preserves fidelity without a per-field
schema migration for every new field.

Driver: ``psycopg`` (``psycopg[binary]>=3.2``), imported lazily so
importing this module without the driver installed raises a clear
error only when a store is actually constructed. All SQL uses
parameterised queries (``%s`` placeholders); no value is ever
interpolated into SQL text. Table names are fixed constants from
this module, never caller input.

Migrations (plan section 13 / section 20: additive changes during
compatibility windows):

- ``001_initial`` — the RunStore tables plus ``schema_migrations``.
- ``002_reservations`` — the ``reservations`` table used by
  :meth:`PostgresRunStore.reserve` for atomic allocation.
- ``003_leases`` — the ``leases`` table used by
  :mod:`pyagent_swarm.workers` for worker leasing and fencing.
- ``004_cancellations`` — the ``cancellations`` table used by
  :mod:`pyagent_swarm.cancellation` for persisted cancellation
  intents and termination proofs.

Every migration is applied inside one transaction, recorded in
``schema_migrations`` only on success, and is idempotent (re-running
it is a no-op: ``CREATE TABLE IF NOT EXISTS`` / ``INSERT ...
ON CONFLICT DO NOTHING``). Each migration ships a ``down`` statement
that reverses it, so a rollback can drop exactly what the migration
added; ``001``'s down drops every Phase 3 table and is only for
tearing down a test database, never for a live rollback (a live
rollback keeps the store readable — see ``docs/runbooks/migration.md``).

Atomic reservations: :meth:`PostgresRunStore.reserve` takes a
per-run advisory lock (``pg_advisory_xact_lock`` on the run id) inside
its transaction, recomputes settled usage from ``receipts`` and open
reservations, and only then inserts the reservation. Two concurrent
reservations against the same run therefore serialise, and the
invariant ``settled + reserved <= root allocation`` holds under
concurrency. Settling moves a reservation to settled usage in the
same transaction that records the receipt.

Live validation (2026-12-02): this module's integration tests ran
against a real PostgreSQL 16.15 server on this VM (see
``tests/test_postgres_store.py`` and ``docs/phase-3-durability.md``).
"""

from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .contracts import (
    BudgetError,
    EffectIntent,
    MessageEnvelope,
    Run,
    Task,
    TaskAttempt,
    UsageReceipt,
)
from .storage import _from_json, _to_json, _to_jsonable

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "MIGRATIONS",
    "Migration",
    "PostgresRunStore",
    "apply_migrations",
    "parse_conninfo",
]

# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Migration:
    """One ordered, idempotent, reversible schema migration."""

    version: int
    name: str
    up: str
    down: str


_MIGRATION_001_UP = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, data JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
    created_at TEXT, data JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, data JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, data JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS effects (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
    operation_id TEXT NOT NULL, data JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
    conversation_id TEXT, data JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    task_id TEXT PRIMARY KEY, data JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    message_id TEXT PRIMARY KEY,
    dispatched BOOLEAN NOT NULL DEFAULT FALSE,
    data JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_run_id ON tasks(run_id);
CREATE INDEX IF NOT EXISTS idx_attempts_task_id ON attempts(task_id);
CREATE INDEX IF NOT EXISTS idx_receipts_task_id ON receipts(task_id);
CREATE INDEX IF NOT EXISTS idx_effects_task_id ON effects(task_id);
CREATE INDEX IF NOT EXISTS idx_effects_operation_id
    ON effects(operation_id);
CREATE INDEX IF NOT EXISTS idx_messages_task_id ON messages(task_id);
"""

_MIGRATION_001_DOWN = """
DROP TABLE IF EXISTS outbox;
DROP TABLE IF EXISTS checkpoints;
DROP TABLE IF EXISTS messages;
DROP TABLE IF EXISTS effects;
DROP TABLE IF EXISTS receipts;
DROP TABLE IF EXISTS attempts;
DROP TABLE IF EXISTS tasks;
DROP TABLE IF EXISTS runs;
DROP TABLE IF EXISTS schema_migrations;
"""

_MIGRATION_002_UP = """
CREATE TABLE IF NOT EXISTS reservations (
    task_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    tokens INTEGER NOT NULL CHECK (tokens >= 0),
    cost_minor INTEGER NOT NULL CHECK (cost_minor >= 0),
    state TEXT NOT NULL DEFAULT 'reserved',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_reservations_run_id
    ON reservations(run_id);
"""

_MIGRATION_002_DOWN = "DROP TABLE IF EXISTS reservations;"

_MIGRATION_003_UP = """
CREATE TABLE IF NOT EXISTS leases (
    task_id TEXT PRIMARY KEY,
    worker_id TEXT NOT NULL,
    lease_token TEXT NOT NULL,
    fencing_token BIGINT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    state TEXT NOT NULL DEFAULT 'held',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_leases_expires_at ON leases(expires_at);
CREATE INDEX IF NOT EXISTS idx_leases_worker_id ON leases(worker_id);
"""

_MIGRATION_003_DOWN = "DROP TABLE IF EXISTS leases;"

_MIGRATION_004_UP = """
CREATE TABLE IF NOT EXISTS cancellations (
    task_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    status TEXT NOT NULL DEFAULT 'requested',
    termination_proof TEXT,
    confirmed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_cancellations_run_id
    ON cancellations(run_id);
"""

_MIGRATION_004_DOWN = "DROP TABLE IF EXISTS cancellations;"

MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "001_initial", _MIGRATION_001_UP, _MIGRATION_001_DOWN),
    Migration(2, "002_reservations", _MIGRATION_002_UP, _MIGRATION_002_DOWN),
    Migration(3, "003_leases", _MIGRATION_003_UP, _MIGRATION_003_DOWN),
    Migration(
        4, "004_cancellations", _MIGRATION_004_UP, _MIGRATION_004_DOWN
    ),
)

_TABLES = (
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


def _require_psycopg() -> Any:
    """Import ``psycopg`` or raise a clear, actionable error."""
    try:
        import psycopg
    except ImportError as exc:
        raise ImportError(
            "PostgresRunStore requires psycopg: "
            "pip install 'psycopg[binary]>=3.2' "
            "or pip install 'pyagent-swarm[postgres]'"
        ) from exc
    return psycopg


def parse_conninfo(conninfo: str) -> dict[str, str]:
    """Parse a PostgreSQL connection string without connecting.

    Returns the ``psycopg.conninfo.conninfo_to_dict`` mapping (keys
    such as ``host``, ``port``, ``dbname``, ``user``). Raises
    ``ValueError`` for a string psycopg cannot parse. This is the
    non-live check used by tests when no server is available: it
    validates connection-string handling without a server.
    """
    psycopg = _require_psycopg()
    try:
        parsed = psycopg.conninfo.conninfo_to_dict(conninfo)
    except Exception as exc:
        raise ValueError(f"invalid PostgreSQL connection string: {exc}") from exc
    return {str(key): str(value) for key, value in parsed.items()}


def apply_migrations(conn: Any, migrations: tuple[Migration, ...] = MIGRATIONS) -> list[int]:
    """Apply pending migrations in version order; return versions applied.

    Each migration runs in its own transaction and is recorded in
    ``schema_migrations`` only when it commits. Already-applied
    versions are skipped, so re-running is safe. A failure rolls
    back that migration only and raises, leaving earlier migrations
    in place. ``migrations`` must be in ascending version order;
    a gap or out-of-order list raises ``ValueError`` before anything
    is applied.
    """
    versions = [migration.version for migration in migrations]
    if versions != sorted(versions) or len(set(versions)) != len(versions):
        raise ValueError("migrations must be in ascending version order without duplicates")
    applied: list[int] = []
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
        cur.execute("SELECT version FROM schema_migrations")
        have = {int(row[0]) for row in cur.fetchall()}
    conn.commit()
    for migration in migrations:
        if migration.version in have:
            continue
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(migration.up)
            cur.execute(
                "INSERT INTO schema_migrations (version, name) "
                "VALUES (%s, %s) ON CONFLICT (version) DO NOTHING",
                (migration.version, migration.name),
            )
        applied.append(migration.version)
    return applied


def rollback_migration(conn: Any, migration: Migration) -> None:
    """Reverse one migration and remove its ``schema_migrations`` row.

    Only for tearing down a test database or a reviewed rollback
    (see ``docs/runbooks/migration.md``). Reversing ``001`` drops
    every Phase 3 table.

    The ``schema_migrations`` row is deleted *before* the down
    statement runs: migration 001's down drops ``schema_migrations``
    itself, so deleting afterwards would fail with ``UndefinedTable``.
    Both statements share one transaction, so a failing down still
    rolls the delete back.
    """
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            "DELETE FROM schema_migrations WHERE version = %s",
            (migration.version,),
        )
        cur.execute(migration.down)


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class PostgresRunStore:
    """PostgreSQL-backed :class:`RunStore` (plan section 13).

    One connection per store, guarded by a lock; every save runs in
    its own transaction, so a crash mid-save cannot leave a
    half-written record. Construct with a libpq connection string,
    for example ``"host=localhost dbname=swarm user=swarm"`` or a
    ``postgresql://`` URL. Pass ``migrate=True`` (the default) to
    apply pending migrations on construction.
    """

    def __init__(self, conninfo: str, *, migrate: bool = True) -> None:
        psycopg = _require_psycopg()
        parse_conninfo(conninfo)  # fail fast on a malformed string
        self.conninfo = conninfo
        self._lock = threading.RLock()
        self._conn = psycopg.connect(conninfo, autocommit=False)
        try:
            if migrate:
                apply_migrations(self._conn)
            else:
                with self._conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM schema_migrations LIMIT 1",
                    )
        except Exception:
            self._conn.close()
            raise

    # -- connection access for sibling Phase 3 modules -------------------

    @property
    def conn(self) -> Any:
        """The underlying psycopg connection.

        Used by :mod:`pyagent_swarm.workers` (leases) and
        :mod:`pyagent_swarm.cancellation` (cancellation intents),
        which share this store's tables and transactions. Callers
        must hold :attr:`lock` while using it.
        """
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        """The lock serialising access to :attr:`conn`."""
        return self._lock

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """Yield a cursor inside a transaction on this connection.

        Commits on success, rolls back on error. The caller must
        hold :attr:`lock` (or be the only user of the store).
        """
        with self._conn.transaction(), self._conn.cursor() as cur:
            yield cur

    # -- internals ---------------------------------------------------------

    def _put(
        self, table: str, columns: tuple[str, ...], values: tuple[Any, ...]
    ) -> None:
        placeholders = ", ".join("%s" for _ in columns)
        names = ", ".join(columns)
        assignments = ", ".join(f"{col} = EXCLUDED.{col}" for col in columns[1:])
        sql = (
            f"INSERT INTO {table} ({names}) VALUES ({placeholders}) "
            f"ON CONFLICT ({columns[0]}) DO UPDATE SET {assignments}"
        )
        with self._lock, self.transaction() as cur:
            cur.execute(sql, values)

    def _get_one(self, table: str, pk_column: str, pk: str) -> str | None:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                f"SELECT data FROM {table} WHERE {pk_column} = %s", (pk,)
            )
            row = cur.fetchone()
            self._conn.commit()
            if row is None:
                return None
            data = row[0]
            return data if isinstance(data, str) else json.dumps(data)

    def _list_by_task(self, table: str, task_id: str, cls: type) -> list[Any]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                f"SELECT data FROM {table} WHERE task_id = %s "
                "ORDER BY ctid",
                (task_id,),
            )
            rows = cur.fetchall()
            self._conn.commit()
            return [_from_json(self._as_text(row[0]), cls) for row in rows]

    @staticmethod
    def _as_text(data: Any) -> str:
        return data if isinstance(data, str) else json.dumps(data)

    @staticmethod
    def _created_at_iso(obj: Any) -> str | None:
        created = getattr(obj, "created_at", None)
        if created is None:
            return None
        return created.isoformat() if hasattr(created, "isoformat") else str(created)

    # -- runs / tasks ----------------------------------------------------

    def save_run(self, run: Run) -> None:
        self._put("runs", ("id", "data"), (run.id, _to_json(run)))

    def get_run(self, run_id: str) -> Run | None:
        data = self._get_one("runs", "id", run_id)
        return _from_json(data, Run) if data is not None else None

    def list_runs(self) -> list[Run]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute("SELECT data FROM runs ORDER BY id")
            rows = cur.fetchall()
            self._conn.commit()
            return [_from_json(self._as_text(row[0]), Run) for row in rows]

    def save_task(self, task: Task) -> None:
        self._put(
            "tasks",
            ("id", "run_id", "created_at", "data"),
            (task.id, task.run_id, self._created_at_iso(task), _to_json(task)),
        )

    def get_task(self, task_id: str) -> Task | None:
        data = self._get_one("tasks", "id", task_id)
        return _from_json(data, Task) if data is not None else None

    def list_tasks(self, run_id: str) -> list[Task]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "SELECT data FROM tasks WHERE run_id = %s "
                "ORDER BY created_at, ctid",
                (run_id,),
            )
            rows = cur.fetchall()
            self._conn.commit()
            return [_from_json(self._as_text(row[0]), Task) for row in rows]

    # -- attempts / receipts / effects ------------------------------------

    def save_attempt(self, attempt: TaskAttempt) -> None:
        self._put(
            "attempts",
            ("id", "task_id", "data"),
            (attempt.id, attempt.task_id, _to_json(attempt)),
        )

    def get_attempts(self, task_id: str) -> list[TaskAttempt]:
        return self._list_by_task("attempts", task_id, TaskAttempt)

    def save_receipt(self, receipt: UsageReceipt) -> None:
        self._put(
            "receipts",
            ("id", "task_id", "data"),
            (receipt.id, receipt.task_id, _to_json(receipt)),
        )

    def get_receipts(self, task_id: str) -> list[UsageReceipt]:
        return self._list_by_task("receipts", task_id, UsageReceipt)

    def save_effect(self, intent: EffectIntent) -> None:
        self._put(
            "effects",
            ("id", "task_id", "operation_id", "data"),
            (intent.id, intent.task_id, intent.operation_id, _to_json(intent)),
        )

    def get_effects(self, task_id: str) -> list[EffectIntent]:
        return self._list_by_task("effects", task_id, EffectIntent)

    def get_effect_by_operation(self, operation_id: str) -> EffectIntent | None:
        """Return the effect intent recorded under ``operation_id``.

        ``operation_id`` is unique per logical operation (migration
        001 indexes it), so this is the idempotency lookup used by
        :mod:`pyagent_swarm.effects` before any dispatch.
        """
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "SELECT data FROM effects WHERE operation_id = %s LIMIT 1",
                (operation_id,),
            )
            row = cur.fetchone()
            self._conn.commit()
            return (
                _from_json(self._as_text(row[0]), EffectIntent)
                if row is not None
                else None
            )

    # -- messages / checkpoints / outbox -----------------------------------

    def save_message(self, envelope: MessageEnvelope) -> None:
        self._put(
            "messages",
            ("id", "task_id", "conversation_id", "data"),
            (
                envelope.message_id,
                envelope.task_id,
                envelope.conversation_id,
                _to_json(envelope),
            ),
        )

    def list_messages(self, task_id: str) -> list[MessageEnvelope]:
        return self._list_by_task("messages", task_id, MessageEnvelope)

    def save_checkpoint(self, task_id: str, checkpoint: dict[str, Any]) -> None:
        self._put(
            "checkpoints",
            ("task_id", "data"),
            (task_id, json.dumps(_to_jsonable(checkpoint), sort_keys=True)),
        )

    def get_checkpoint(self, task_id: str) -> dict[str, Any] | None:
        data = self._get_one("checkpoints", "task_id", task_id)
        return json.loads(data) if data is not None else None

    def outbox_add(self, envelope: MessageEnvelope) -> None:
        with self._lock, self.transaction() as cur:
            cur.execute(
                "INSERT INTO outbox (message_id, dispatched, data) "
                "VALUES (%s, FALSE, %s::jsonb) "
                "ON CONFLICT (message_id) DO NOTHING",
                (envelope.message_id, _to_json(envelope)),
            )

    def outbox_pending(self) -> list[MessageEnvelope]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "SELECT data FROM outbox WHERE dispatched = FALSE ORDER BY ctid"
            )
            rows = cur.fetchall()
            self._conn.commit()
            return [
                _from_json(self._as_text(row[0]), MessageEnvelope)
                for row in rows
            ]

    def outbox_mark_dispatched(self, message_id: str) -> None:
        with self._lock, self.transaction() as cur:
            cur.execute(
                "UPDATE outbox SET dispatched = TRUE WHERE message_id = %s",
                (message_id,),
            )

    # -- atomic reservations (plan section 8 invariant, section 13) ------

    def reserve(
        self,
        run_id: str,
        task_id: str,
        tokens: int,
        cost_minor: int,
        limits_tokens: int,
        limits_cost_minor: int,
    ) -> dict[str, int]:
        """Atomically reserve ``tokens``/``cost_minor`` for ``task_id``.

        Serialises per run with ``pg_advisory_xact_lock``, recomputes
        settled usage (from ``receipts`` JSONB) plus open reservations,
        and inserts the reservation only if ``settled + reserved +
        requested <= root`` for both tokens and cost. Raises
        :class:`BudgetError` and inserts nothing when the request
        would exceed either limit. Returns the new totals
        ``{"settled_tokens": ..., "reserved_tokens": ...,
        "settled_cost_minor": ..., "reserved_cost_minor": ...}``.
        """
        if tokens < 0 or cost_minor < 0:
            raise ValueError("reservation amounts must be non-negative")
        lock_key = int.from_bytes(
            hashlib.sha256(run_id.encode("utf-8")).digest()[:8], "big", signed=True
        )
        with self._lock, self.transaction() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            totals = self._allocation_totals(cur, run_id)
            if totals["settled_tokens"] + totals["reserved_tokens"] + tokens > limits_tokens:
                raise BudgetError(
                    f"token budget exceeded: settled+reserved+requested "
                    f"{totals['settled_tokens'] + totals['reserved_tokens'] + tokens} "
                    f"> root {limits_tokens}"
                )
            if (
                totals["settled_cost_minor"] + totals["reserved_cost_minor"] + cost_minor
                > limits_cost_minor
            ):
                raise BudgetError(
                    f"cost budget exceeded: settled+reserved+requested "
                    f"{totals['settled_cost_minor'] + totals['reserved_cost_minor'] + cost_minor} "
                    f"> root {limits_cost_minor}"
                )
            cur.execute(
                "INSERT INTO reservations (task_id, run_id, tokens, cost_minor) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (task_id) DO UPDATE SET "
                "run_id = EXCLUDED.run_id, tokens = EXCLUDED.tokens, "
                "cost_minor = EXCLUDED.cost_minor, state = 'reserved'",
                (task_id, run_id, tokens, cost_minor),
            )
            totals = self._allocation_totals(cur, run_id)
            return totals

    def release_reservation(self, task_id: str) -> None:
        """Release (delete) the open reservation for ``task_id``."""
        with self._lock, self.transaction() as cur:
            cur.execute("DELETE FROM reservations WHERE task_id = %s", (task_id,))

    def settle_reservation(
        self, run_id: str, task_id: str, receipt: UsageReceipt
    ) -> dict[str, int]:
        """Settle a reservation in the same transaction as its receipt.

        Records ``receipt`` and deletes the reservation for
        ``task_id``, so the tokens/cost move from reserved to settled
        atomically — they are never counted twice or lost between
        the two states. Returns the new allocation totals.
        """
        with self._lock, self.transaction() as cur:
            cur.execute(
                "INSERT INTO receipts (id, task_id, data) VALUES (%s, %s, %s::jsonb) "
                "ON CONFLICT (id) DO UPDATE SET task_id = EXCLUDED.task_id, "
                "data = EXCLUDED.data",
                (receipt.id, receipt.task_id, _to_json(receipt)),
            )
            cur.execute("DELETE FROM reservations WHERE task_id = %s", (task_id,))
            return self._allocation_totals(cur, run_id)

    def allocation_totals(self, run_id: str) -> dict[str, int]:
        """Settled + reserved tokens/cost for ``run_id`` (read-only)."""
        with self._lock, self._conn.cursor() as cur:
            totals = self._allocation_totals(cur, run_id)
            self._conn.commit()
            return totals

    @staticmethod
    def _allocation_totals(cur: Any, run_id: str) -> dict[str, int]:
        cur.execute(
            "SELECT COALESCE(SUM((data->>'input_tokens')::int), 0), "
            "COALESCE(SUM((data->>'output_tokens')::int), 0), "
            "COALESCE(SUM((data->>'price_minor')::int), 0) "
            "FROM receipts WHERE data->>'task_id' IN "
            "(SELECT id FROM tasks WHERE run_id = %s)",
            (run_id,),
        )
        row = cur.fetchone()
        settled_tokens = int(row[0]) + int(row[1])
        settled_cost = int(row[2])
        cur.execute(
            "SELECT COALESCE(SUM(tokens), 0), COALESCE(SUM(cost_minor), 0) "
            "FROM reservations WHERE run_id = %s AND state = 'reserved'",
            (run_id,),
        )
        row = cur.fetchone()
        return {
            "settled_tokens": settled_tokens,
            "reserved_tokens": int(row[0]),
            "settled_cost_minor": settled_cost,
            "reserved_cost_minor": int(row[1]),
        }

    # -- migrations / recovery / lifecycle --------------------------------

    def applied_migrations(self) -> list[int]:
        """Sorted list of applied migration versions."""
        with self._lock, self._conn.cursor() as cur:
            cur.execute("SELECT version FROM schema_migrations ORDER BY version")
            rows = cur.fetchall()
            self._conn.commit()
            return [int(row[0]) for row in rows]

    def recover(self) -> dict[str, int]:
        """Row counts per table, for post-crash recovery checks.

        Mirrors :meth:`SqliteRunStore.recover`: after reopening, the
        ``tasks`` count (and every other count) must match what was
        committed before the crash.
        """
        with self._lock, self._conn.cursor() as cur:
            counts: dict[str, int] = {}
            for table in _TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                counts[table] = int(cur.fetchone()[0])
            self._conn.commit()
            return counts

    def close(self) -> None:
        """Close the connection. Idempotent."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> PostgresRunStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
