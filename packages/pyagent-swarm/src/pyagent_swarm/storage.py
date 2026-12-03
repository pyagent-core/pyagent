"""Durable run storage for PyAgent Swarm (component B).

Implements plan section 13 (persistence, recovery, and external
effects): ``RunStore`` owns tasks, attempts, protocol state,
reservations, inbox/outbox, checkpoints, and effect intents. The
single-process profile uses SQLite; :class:`InMemoryRunStore` is the
deterministic in-memory store for tests. Each dataclass is stored as
one JSON row (one JSON column plus an id column), which preserves
fidelity without a per-field schema migration for every new field.

Standard library only (``sqlite3``, ``threading``, ``json``).
Python 3.11+.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime
from enum import Enum
from types import UnionType
from typing import TYPE_CHECKING, Any, TypeVar, get_args, get_origin, get_type_hints

from .contracts import (
    EffectIntent,
    MessageEnvelope,
    Run,
    Task,
    TaskAttempt,
    UsageReceipt,
    utcnow,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = [
    "Checkpoint",
    "InMemoryRunStore",
    "RunStore",
    "SqliteRunStore",
    "_from_json",
    "_to_json",
]


# ---------------------------------------------------------------------------
# Checkpoint
# ---------------------------------------------------------------------------


@dataclass
class Checkpoint:
    """A resumable execution checkpoint (plan section 13).

    Identifies the definition digest, protocol and policy versions, and
    backend version the execution state was captured under, so resume
    can require compatible versions or a reviewed migration.
    """

    task_id: str
    definition_digest: str = ""
    protocol_version: str = ""
    policy_version: str = ""
    backend_version: str = ""
    execution_state: dict[str, Any] = field(default_factory=dict)
    pending_obligations: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def _to_jsonable(obj: Any) -> Any:
    """Convert ``obj`` to plain JSON-able data.

    Dataclasses become dicts, datetimes become ISO strings, enums
    become their values, and sets / frozensets / tuples become lists
    (the type hint restores them on decode).
    """
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj):
        return {f.name: _to_jsonable(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {str(key): _to_jsonable(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_to_jsonable(item) for item in obj]
    return str(obj)


def _to_json(obj: Any) -> str:
    """Serialize a dataclass (or a plain dict) to canonical JSON."""
    return json.dumps(_to_jsonable(obj), sort_keys=True)


def _decode(value: Any, hint: Any) -> Any:
    """Decode JSON-plain ``value`` back into the type described by ``hint``."""
    if value is None:
        return None
    if hint is None or hint is Any:
        return value
    origin = get_origin(hint)
    args = get_args(hint)
    if origin is UnionType or (origin is not None and str(origin) == "typing.Union"):
        non_none = [arg for arg in args if arg is not type(None)]
        if value is None:
            return None
        if len(non_none) == 1:
            return _decode(value, non_none[0])
        for arg in non_none:
            try:
                return _decode(value, arg)
            except (ValueError, TypeError, KeyError):
                continue
        return value
    if isinstance(hint, type) and issubclass(hint, datetime):
        if isinstance(value, datetime):
            return value
        return datetime.fromisoformat(value)
    if isinstance(hint, type) and issubclass(hint, Enum):
        return hint(value)
    if isinstance(hint, type) and is_dataclass(hint):
        return _reconstruct(value, hint)
    if origin in (list, set, frozenset):
        item_hint = args[0] if args else Any
        items = [_decode(item, item_hint) for item in value]
        if origin is set:
            return set(items)
        if origin is frozenset:
            return frozenset(items)
        return items
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_decode(item, args[0]) for item in value)
        return tuple(_decode(item, arg) for item, arg in zip(value, args, strict=True))
    if origin is dict:
        value_hint = args[1] if len(args) == 2 else Any
        return {key: _decode(item, value_hint) for key, item in value.items()}
    if isinstance(hint, type) and isinstance(value, hint):
        return value
    if isinstance(hint, type):
        try:
            return hint(value)
        except (ValueError, TypeError):
            return value
    return value


def _reconstruct(data: dict[str, Any], cls: type) -> Any:
    """Rebuild a dataclass instance of ``cls`` from a plain dict."""
    try:
        hints = get_type_hints(cls)
    except Exception:
        hints = {}
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        if f.name not in data:
            continue
        kwargs[f.name] = _decode(data[f.name], hints.get(f.name))
    return cls(**kwargs)


def _from_json(data: str | dict[str, Any], cls: type) -> Any:
    """Deserialize JSON (or an already-parsed dict) into ``cls``."""
    parsed = json.loads(data) if isinstance(data, str) else data
    if is_dataclass(cls):
        return _reconstruct(parsed, cls)
    return parsed


def _created_at_iso(obj: Any) -> str | None:
    created = getattr(obj, "created_at", None)
    if isinstance(created, datetime):
        return created.isoformat()
    if isinstance(created, str):
        return created
    return None


# ---------------------------------------------------------------------------
# RunStore ABC
# ---------------------------------------------------------------------------


class RunStore(ABC):
    """Authoritative durable store for runs (plan section 13)."""

    @abstractmethod
    def save_run(self, run: Run) -> None: ...

    @abstractmethod
    def get_run(self, run_id: str) -> Run | None: ...

    @abstractmethod
    def list_runs(self) -> list[Run]: ...

    @abstractmethod
    def save_task(self, task: Task) -> None: ...

    @abstractmethod
    def get_task(self, task_id: str) -> Task | None: ...

    @abstractmethod
    def list_tasks(self, run_id: str) -> list[Task]: ...

    @abstractmethod
    def save_attempt(self, attempt: TaskAttempt) -> None: ...

    @abstractmethod
    def get_attempts(self, task_id: str) -> list[TaskAttempt]: ...

    @abstractmethod
    def save_receipt(self, receipt: UsageReceipt) -> None: ...

    @abstractmethod
    def get_receipts(self, task_id: str) -> list[UsageReceipt]: ...

    @abstractmethod
    def save_effect(self, intent: EffectIntent) -> None: ...

    @abstractmethod
    def get_effects(self, task_id: str) -> list[EffectIntent]: ...

    @abstractmethod
    def get_effect_by_operation(self, operation_id: str) -> EffectIntent | None:
        """The intent recorded under ``operation_id``, if any.

        This is the idempotency lookup made before every dispatch, so it
        must answer from what was persisted, including after a restart.
        """

    @abstractmethod
    def save_message(self, envelope: MessageEnvelope) -> None: ...

    @abstractmethod
    def list_messages(self, task_id: str) -> list[MessageEnvelope]: ...

    @abstractmethod
    def save_checkpoint(self, task_id: str, checkpoint: dict[str, Any]) -> None: ...

    @abstractmethod
    def get_checkpoint(self, task_id: str) -> dict[str, Any] | None: ...

    @abstractmethod
    def outbox_add(self, envelope: MessageEnvelope) -> None: ...

    @abstractmethod
    def outbox_pending(self) -> list[MessageEnvelope]: ...

    @abstractmethod
    def outbox_mark_dispatched(self, message_id: str) -> None: ...


def _upsert(records: list[Any], record: Any, key: str) -> None:
    """Replace the record with the same ``key`` value, or append it."""
    value = getattr(record, key)
    for index, existing in enumerate(records):
        if getattr(existing, key) == value:
            records[index] = record
            return
    records.append(record)


# ---------------------------------------------------------------------------
# In-memory store
# ---------------------------------------------------------------------------


class InMemoryRunStore(RunStore):
    """Deterministic dict-backed store.

    Deep-copies on save and on get, so callers cannot mutate stored
    state through a returned object (or mutate a saved object and
    change what is stored). Thread-safe under an ``RLock``.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, Run] = {}
        self._tasks: dict[str, Task] = {}
        self._attempts: dict[str, list[TaskAttempt]] = {}
        self._receipts: dict[str, list[UsageReceipt]] = {}
        self._effects: dict[str, list[EffectIntent]] = {}
        self._messages: dict[str, list[MessageEnvelope]] = {}
        self._checkpoints: dict[str, dict[str, Any]] = {}
        self._outbox: list[MessageEnvelope] = []
        self._outbox_dispatched: set[str] = set()

    def save_run(self, run: Run) -> None:
        with self._lock:
            self._runs[run.id] = copy.deepcopy(run)

    def get_run(self, run_id: str) -> Run | None:
        with self._lock:
            run = self._runs.get(run_id)
            return copy.deepcopy(run) if run is not None else None

    def list_runs(self) -> list[Run]:
        with self._lock:
            runs = sorted(self._runs.values(), key=lambda r: r.id)
            return copy.deepcopy(runs)

    def save_task(self, task: Task) -> None:
        with self._lock:
            self._tasks[task.id] = copy.deepcopy(task)

    def get_task(self, task_id: str) -> Task | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return copy.deepcopy(task) if task is not None else None

    def list_tasks(self, run_id: str) -> list[Task]:
        with self._lock:
            tasks = [task for task in self._tasks.values() if task.run_id == run_id]
            tasks.sort(key=lambda t: (t.created_at, t.id))
            return copy.deepcopy(tasks)

    def save_attempt(self, attempt: TaskAttempt) -> None:
        with self._lock:
            records = self._attempts.setdefault(attempt.task_id, [])
            _upsert(records, copy.deepcopy(attempt), "id")

    def get_attempts(self, task_id: str) -> list[TaskAttempt]:
        with self._lock:
            return copy.deepcopy(self._attempts.get(task_id, []))

    def save_receipt(self, receipt: UsageReceipt) -> None:
        with self._lock:
            records = self._receipts.setdefault(receipt.task_id, [])
            _upsert(records, copy.deepcopy(receipt), "id")

    def get_receipts(self, task_id: str) -> list[UsageReceipt]:
        with self._lock:
            return copy.deepcopy(self._receipts.get(task_id, []))

    def save_effect(self, intent: EffectIntent) -> None:
        with self._lock:
            records = self._effects.setdefault(intent.task_id, [])
            _upsert(records, copy.deepcopy(intent), "id")

    def get_effects(self, task_id: str) -> list[EffectIntent]:
        with self._lock:
            return copy.deepcopy(self._effects.get(task_id, []))

    def get_effect_by_operation(self, operation_id: str) -> EffectIntent | None:
        with self._lock:
            for records in self._effects.values():
                for intent in records:
                    if intent.operation_id == operation_id:
                        return copy.deepcopy(intent)
            return None

    def save_message(self, envelope: MessageEnvelope) -> None:
        with self._lock:
            records = self._messages.setdefault(envelope.task_id, [])
            _upsert(records, copy.deepcopy(envelope), "message_id")

    def list_messages(self, task_id: str) -> list[MessageEnvelope]:
        with self._lock:
            return copy.deepcopy(self._messages.get(task_id, []))

    def save_checkpoint(self, task_id: str, checkpoint: dict[str, Any]) -> None:
        with self._lock:
            self._checkpoints[task_id] = copy.deepcopy(checkpoint)

    def get_checkpoint(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            checkpoint = self._checkpoints.get(task_id)
            return copy.deepcopy(checkpoint) if checkpoint is not None else None

    def outbox_add(self, envelope: MessageEnvelope) -> None:
        with self._lock:
            if any(item.message_id == envelope.message_id for item in self._outbox):
                return
            self._outbox.append(copy.deepcopy(envelope))

    def outbox_pending(self) -> list[MessageEnvelope]:
        with self._lock:
            return copy.deepcopy(
                [item for item in self._outbox if item.message_id not in self._outbox_dispatched]
            )

    def outbox_mark_dispatched(self, message_id: str) -> None:
        with self._lock:
            self._outbox_dispatched.add(message_id)

    def recover(self) -> dict[str, int]:
        """Counts per collection, mirroring :meth:`SqliteRunStore.recover`."""
        with self._lock:
            return {
                "runs": len(self._runs),
                "tasks": len(self._tasks),
                "attempts": sum(len(v) for v in self._attempts.values()),
                "receipts": sum(len(v) for v in self._receipts.values()),
                "effects": sum(len(v) for v in self._effects.values()),
                "messages": sum(len(v) for v in self._messages.values()),
                "checkpoints": len(self._checkpoints),
                "outbox": len(self._outbox),
            }


# ---------------------------------------------------------------------------
# SQLite store
# ---------------------------------------------------------------------------

_TABLES = (
    "runs",
    "tasks",
    "attempts",
    "receipts",
    "effects",
    "messages",
    "checkpoints",
    "outbox",
)


_T = TypeVar("_T")


class SqliteRunStore(RunStore):
    """SQLite-backed store for the single-process profile (plan section 13).

    One JSON row per record (``id`` + ``data`` columns, with ``run_id`` /
    ``task_id`` / ``created_at`` columns where they support the indexed
    queries). Every save runs in its own transaction
    (``BEGIN IMMEDIATE`` ... ``COMMIT``), so a crash mid-save cannot
    leave a half-written record. ``recover`` counts rows per table and
    is used after a crash to prove no committed task was lost.
    """

    def __init__(self, path: str | Path, timeout: float = 5.0) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
            self._create_tables()

    def _create_tables(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                created_at TEXT, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS attempts (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS receipts (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS effects (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                conversation_id TEXT, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                task_id TEXT PRIMARY KEY, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                message_id TEXT PRIMARY KEY,
                dispatched INTEGER NOT NULL DEFAULT 0,
                data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_run_id ON tasks(run_id);
            CREATE INDEX IF NOT EXISTS idx_attempts_task_id
                ON attempts(task_id);
            CREATE INDEX IF NOT EXISTS idx_receipts_task_id
                ON receipts(task_id);
            CREATE INDEX IF NOT EXISTS idx_effects_task_id
                ON effects(task_id);
            CREATE INDEX IF NOT EXISTS idx_messages_task_id
                ON messages(task_id);
            """
        )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _put(self, table: str, columns: tuple[str, ...], values: tuple[Any, ...]) -> None:
        placeholders = ", ".join("?" for _ in columns)
        names = ", ".join(columns)
        with self._transaction():
            self._conn.execute(
                f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({placeholders})",
                values,
            )

    def _get_one(self, table: str, pk_column: str, pk: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT data FROM {table} WHERE {pk_column} = ?",
                (pk,),
            ).fetchone()
            return row["data"] if row is not None else None

    def _list_by_task(self, table: str, task_id: str, cls: type[_T]) -> list[_T]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT data FROM {table} WHERE task_id = ? ORDER BY rowid",
                (task_id,),
            ).fetchall()
            return [_from_json(row["data"], cls) for row in rows]

    # -- runs / tasks ----------------------------------------------------

    def save_run(self, run: Run) -> None:
        self._put("runs", ("id", "data"), (run.id, _to_json(run)))

    def get_run(self, run_id: str) -> Run | None:
        data = self._get_one("runs", "id", run_id)
        return _from_json(data, Run) if data is not None else None

    def list_runs(self) -> list[Run]:
        with self._lock:
            rows = self._conn.execute("SELECT data FROM runs ORDER BY id").fetchall()
            return [_from_json(row["data"], Run) for row in rows]

    def save_task(self, task: Task) -> None:
        self._put(
            "tasks",
            ("id", "run_id", "created_at", "data"),
            (task.id, task.run_id, _created_at_iso(task), _to_json(task)),
        )

    def get_task(self, task_id: str) -> Task | None:
        data = self._get_one("tasks", "id", task_id)
        return _from_json(data, Task) if data is not None else None

    def list_tasks(self, run_id: str) -> list[Task]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM tasks WHERE run_id = ? ORDER BY created_at, rowid",
                (run_id,),
            ).fetchall()
            return [_from_json(row["data"], Task) for row in rows]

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
            ("id", "task_id", "data"),
            (intent.id, intent.task_id, _to_json(intent)),
        )

    def get_effects(self, task_id: str) -> list[EffectIntent]:
        return self._list_by_task("effects", task_id, EffectIntent)

    def get_effect_by_operation(self, operation_id: str) -> EffectIntent | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM effects WHERE json_extract(data, '$.operation_id') = ? LIMIT 1",
                (operation_id,),
            ).fetchone()
            return _from_json(row["data"], EffectIntent) if row is not None else None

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
        with self._transaction():
            self._conn.execute(
                "INSERT OR IGNORE INTO outbox (message_id, dispatched, data) VALUES (?, 0, ?)",
                (envelope.message_id, _to_json(envelope)),
            )

    def outbox_pending(self) -> list[MessageEnvelope]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM outbox WHERE dispatched = 0 ORDER BY rowid"
            ).fetchall()
            return [_from_json(row["data"], MessageEnvelope) for row in rows]

    def outbox_mark_dispatched(self, message_id: str) -> None:
        with self._transaction():
            self._conn.execute(
                "UPDATE outbox SET dispatched = 1 WHERE message_id = ?",
                (message_id,),
            )

    # -- recovery / lifecycle ----------------------------------------------

    def recover(self) -> dict[str, int]:
        """Row counts per table, for post-crash recovery checks.

        A crash must lose no committed task: after reopening, the
        ``tasks`` count (and every other count) must match what was
        committed before the crash.
        """
        with self._lock:
            counts: dict[str, int] = {}
            for table in _TABLES:
                row = self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                counts[table] = int(row["n"])
            return counts

    def close(self) -> None:
        """Close the SQLite connection. Idempotent."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> SqliteRunStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
