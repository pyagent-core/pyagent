"""Cancellation: persist the intent, propagate, confirm only on proof.

Implements plan section 13 (cancellation) and the Phase 3
acceptance gate (plan section 17): cancellation is reported as
confirmed only after managed termination is established. Until
then the cancellation is ``requested`` / ``propagated`` / ``uncertain`` —
never ``confirmed``.

Lifecycle of a cancellation, persisted in the store:

1.  ``request`` — the intent is persisted (in the ``cancellations``
    table on a :class:`PostgresRunStore`, migration 004; in memory
    otherwise) with a reason and a requester, before anything is
    told to the worker. A duplicate request for the same task
    returns the existing record.
2.  ``propagate`` — the intent is delivered to the worker/lease
    holder (the caller supplies the delivery: a lease release, a
    backend cancel call, a message). The record becomes
    ``propagated`` and the task is moved to ``CANCELLED`` in the
    store only when the propagation is recorded — the task state
    change and the cancellation record are the same logical step.
3.  ``confirm`` — only after managed termination is established:
    either a worker acknowledgement (the worker reports it stopped
    cleanly) or a fencing/termination proof (the lease was fenced
    and replaced, or the deployment terminated the worker process
    and reports the termination). The record becomes ``confirmed``
    with the proof attached.
4.  If termination cannot be established — the worker is silent,
    the lease expired with no replacement, the backend reports
    "unknown" — the record becomes ``uncertain`` with the reason
    recorded. ``uncertain`` is a terminal record state, not a
    failure to record: it says honestly that the task may still be
    running somewhere.

:cancellation status is deliberately separate from task state: a
task can be ``CANCELLED`` in the store (no new work will be admitted
for it) while its cancellation is still ``uncertain`` (the old worker
may not have stopped yet). Callers must read the cancellation
record, not the task state, to know whether termination is proven.

Standard library only, except for the optional Postgres persistence.
Python 3.11+.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .contracts import SwarmError, Task, TaskState, utcnow

if TYPE_CHECKING:
    from datetime import datetime

    from .storage import RunStore

__all__ = [
    "CancellationManager",
    "CancellationRecord",
    "CancellationStatus",
    "UnconfirmedCancellationError",
]


class UnconfirmedCancellationError(SwarmError):
    """A cancellation was asked to confirm without termination proof."""


class CancellationStatus:
    """States of a persisted cancellation intent."""

    REQUESTED = "requested"
    PROPAGATED = "propagated"
    CONFIRMED = "confirmed"
    UNCERTAIN = "uncertain"


@dataclass
class CancellationRecord:
    """One persisted cancellation intent and its termination outcome."""

    task_id: str
    run_id: str
    reason: str
    requested_by: str
    status: str = CancellationStatus.REQUESTED
    requested_at: datetime = field(default_factory=utcnow)
    termination_proof: str | None = None
    confirmed_at: datetime | None = None


class CancellationManager:
    """Persists cancellation intents and confirms them only on proof."""

    def __init__(self, store: RunStore | None = None) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._records: dict[str, CancellationRecord] = {}

    # -- persistence ---------------------------------------------------------

    def _load(self, task_id: str) -> CancellationRecord | None:
        store = self._store
        if store is not None and hasattr(store, "conn"):
            pg_store = store  # PostgresRunStore
            with pg_store.lock, pg_store.conn.cursor() as cur:  # type: ignore[attr-defined]
                cur.execute(
                    "SELECT task_id, run_id, reason, requested_by, status, "
                    "requested_at, termination_proof, confirmed_at "
                    "FROM cancellations WHERE task_id = %s",
                    (task_id,),
                )
                row = cur.fetchone()
                pg_store.conn.commit()
                if row is None:
                    return None
                return CancellationRecord(
                    task_id=row[0],
                    run_id=row[1],
                    reason=row[2],
                    requested_by=row[3],
                    status=row[4],
                    requested_at=row[5],
                    termination_proof=row[6],
                    confirmed_at=row[7],
                )
        with self._lock:
            record = self._records.get(task_id)
            return (
                CancellationRecord(**vars(record)) if record is not None else None
            )

    def _save(self, record: CancellationRecord) -> None:
        store = self._store
        if store is not None and hasattr(store, "conn"):
            pg_store = store  # PostgresRunStore
            with pg_store.lock, pg_store.transaction() as cur:  # type: ignore[attr-defined]
                cur.execute(
                    "INSERT INTO cancellations (task_id, run_id, reason, "
                    "requested_by, status, termination_proof, confirmed_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (task_id) DO UPDATE SET "
                    "status = EXCLUDED.status, "
                    "termination_proof = EXCLUDED.termination_proof, "
                    "confirmed_at = EXCLUDED.confirmed_at",
                    (
                        record.task_id,
                        record.run_id,
                        record.reason,
                        record.requested_by,
                        record.status,
                        record.termination_proof,
                        record.confirmed_at,
                    ),
                )
            return
        with self._lock:
            self._records[record.task_id] = CancellationRecord(**vars(record))

    # -- lifecycle -----------------------------------------------------------

    def request(
        self, task_id: str, run_id: str, reason: str, requested_by: str
    ) -> CancellationRecord:
        """Persist a cancellation intent; idempotent per task.

        A second request for the same task returns the existing
        record (the first reason/requester stand) — requesting
        cancellation twice must not create two intents or reset a
        ``confirmed`` record to ``requested``.
        """
        if not reason:
            raise ValueError("cancellation reason must be non-empty")
        existing = self._load(task_id)
        if existing is not None:
            return existing
        record = CancellationRecord(
            task_id=task_id,
            run_id=run_id,
            reason=reason,
            requested_by=requested_by,
        )
        self._save(record)
        return record

    def propagate(self, task_id: str, task: Task | None = None) -> CancellationRecord:
        """Record that the cancellation was delivered to the worker.

        Moves ``requested -> propagated``. When ``task`` is given,
        it is also moved to ``CANCELLED`` in the store (a terminal
        transition the runtime's lifecycle allows from a running
        task) so no new work is admitted for it — but the
        cancellation itself is still not confirmed.
        """
        record = self._load(task_id)
        if record is None:
            raise SwarmError(f"no cancellation requested for task {task_id}")
        if record.status == CancellationStatus.CONFIRMED:
            return record
        record.status = CancellationStatus.PROPAGATED
        self._save(record)
        if task is not None and self._store is not None:
            task.state = TaskState.CANCELLED
            task.state_version += 1
            self._store.save_task(task)
        return record

    def confirm(
        self, task_id: str, termination_proof: str
    ) -> CancellationRecord:
        """Confirm termination — only with a proof. No proof, no confirm.

        ``termination_proof`` is either a worker acknowledgement
        (``"worker-ack:<worker-id>:<attempt-id>"``) or a
        fencing/termination proof (``"fenced:<new-fencing-token>"``
        or ``"terminated:<process-id>"``). An empty proof raises
        :class:`UnconfirmedCancellationError` and leaves the record
        unchanged.
        """
        if not termination_proof:
            raise UnconfirmedCancellationError(
                f"cannot confirm cancellation of task {task_id} without "
                f"a termination proof (worker acknowledgement or "
                f"fencing/termination proof)"
            )
        record = self._load(task_id)
        if record is None:
            raise SwarmError(f"no cancellation requested for task {task_id}")
        record.status = CancellationStatus.CONFIRMED
        record.termination_proof = termination_proof
        record.confirmed_at = utcnow()
        self._save(record)
        return record

    def mark_uncertain(self, task_id: str, reason: str) -> CancellationRecord:
        """Record that termination could NOT be established.

        The worker is silent, the backend reports "unknown", the
        lease expired with no replacement — whatever the cause, the
        record says so honestly instead of claiming a confirmation
        that was never established.
        """
        record = self._load(task_id)
        if record is None:
            raise SwarmError(f"no cancellation requested for task {task_id}")
        if record.status == CancellationStatus.CONFIRMED:
            return record
        record.status = CancellationStatus.UNCERTAIN
        record.termination_proof = f"uncertain: {reason}"
        self._save(record)
        return record

    def status(self, task_id: str) -> CancellationRecord | None:
        """The cancellation record for ``task_id``, if one exists."""
        return self._load(task_id)

    def is_confirmed(self, task_id: str) -> bool:
        """True only when termination was established with proof."""
        record = self._load(task_id)
        return record is not None and record.status == CancellationStatus.CONFIRMED

    def list_for_run(self, run_id: str) -> list[CancellationRecord]:
        """Cancellation records for a run, in request order."""
        store = self._store
        if store is not None and hasattr(store, "conn"):
            pg_store = store
            with pg_store.lock, pg_store.conn.cursor() as cur:  # type: ignore[attr-defined]
                cur.execute(
                    "SELECT task_id, run_id, reason, requested_by, status, "
                    "requested_at, termination_proof, confirmed_at "
                    "FROM cancellations WHERE run_id = %s ORDER BY requested_at",
                    (run_id,),
                )
                rows = cur.fetchall()
                pg_store.conn.commit()
                return [
                    CancellationRecord(
                        task_id=row[0],
                        run_id=row[1],
                        reason=row[2],
                        requested_by=row[3],
                        status=row[4],
                        requested_at=row[5],
                        termination_proof=row[6],
                        confirmed_at=row[7],
                    )
                    for row in rows
                ]
        with self._lock:
            records = [r for r in self._records.values() if r.run_id == run_id]
            records.sort(key=lambda r: r.requested_at)
            return [CancellationRecord(**vars(r)) for r in records]
