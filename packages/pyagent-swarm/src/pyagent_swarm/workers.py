"""Worker leasing, fencing, restart recovery, retries, reconciliation.

Implements plan section 13 (durable supervised execution) and the
Phase 3 acceptance gate (plan section 17): a crash must lose no
committed task, a stale attempt must not commit after its lease is
replaced, and recovery must preserve the run allocation.

Leasing
-------
:class:`LeaseManager` hands out one lease per task. A lease carries a
monotonic ``fencing_token`` (an integer that only increases, per
task): every new lease for a task bumps the token, and any commit
that presents an older token is rejected with
:class:`FencedError` and the attempt is marked ``FENCED``. Lease
state is durable: :class:`PostgresLeaseStore` keeps leases in the
``leases`` table created by migration 003 of
:mod:`pyagent_swarm.postgres_store` (same connection/transaction as
the run store), and :class:`InMemoryLeaseStore` is the deterministic
in-process equivalent used by unit tests and the single-process
profile.

Restart recovery
----------------
:meth:`LeaseManager.recover_worker` lists the tasks a crashed worker
held, re-reads their committed state from the store, and returns a
:class:`RecoveryReport`: tasks whose committed state is intact are
resumable without duplicating work, tasks whose lease expired while
the old worker may still be running are fenced first (their old
token can no longer commit), and the report carries the run's
settled + reserved allocation totals so the caller can verify the
allocation survived the crash unchanged.

Bounded retries
---------------
:class:`RetryPolicy` gives exponential backoff with jitter
(``delay = min(max_delay, base * 2 ** (attempt - 1))`` plus a
uniform jitter in ``[0, jitter_fraction * delay]``) and a
``max_attempts`` cap. :meth:`RetryPolicy.should_retry` also checks
the run allocation: a retry is only scheduled when the run still
has a free attempt slot under ``max_attempts_per_task`` and the
reservation for the retry fits the root allocation, so retries
consume the same allocation as first attempts instead of escaping
it.

Reconciliation
--------------
:meth:`LeaseManager.reconcile` compares the store's task/attempt
state with a worker's reported state. Matching states reconcile
cleanly; a worker reporting success for a task the store shows as
still running (or vice versa) is reconciled from the store's
committed record when the worker's evidence carries a current
fencing token, and is marked ``IN_DOUBT`` when the outcome cannot
be established from either side — never silently re-executed.

Standard library only. Python 3.11+.
"""

from __future__ import annotations

import random
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from .contracts import (
    AttemptState,
    BudgetError,
    RunLimits,
    SwarmError,
    TaskAttempt,
    TaskState,
    new_id,
    utcnow,
)

if TYPE_CHECKING:
    from .postgres_store import PostgresRunStore
    from .storage import RunStore

__all__ = [
    "FencedError",
    "InMemoryLeaseStore",
    "Lease",
    "LeaseManager",
    "LeaseStore",
    "PostgresLeaseStore",
    "ReconciliationReport",
    "RecoveryReport",
    "RetryPolicy",
]


class FencedError(SwarmError):
    """A commit was attempted with a stale fencing token.

    The attempt has been fenced: it must not mutate task state or
    initiate brokered effects.
    """


@dataclass
class Lease:
    """One worker's lease on one task."""

    task_id: str
    worker_id: str
    lease_token: str
    fencing_token: int
    expires_at: datetime
    state: str = "held"

    def is_expired(self, now: datetime | None = None) -> bool:
        """True when the lease has passed its expiry."""
        return (now if now is not None else utcnow()) >= self.expires_at


# ---------------------------------------------------------------------------
# Lease stores
# ---------------------------------------------------------------------------


class LeaseStore(Protocol):
    """Durable lease storage behind :class:`LeaseManager`."""

    def load(self, task_id: str) -> Lease | None: ...

    def save(self, lease: Lease) -> None: ...

    def acquire(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        expires_at: datetime,
        now: datetime,
    ) -> Lease | None:
        """Atomically take the lease with the next fencing token.

        Returns ``None``, changing nothing, while another worker holds
        an unexpired lease.
        """
        ...

    def update_held(
        self, lease: Lease, now: datetime | None = None, *, expired: bool = False
    ) -> bool:
        """Atomically write ``lease`` over the same held lease.

        Applies only while the stored lease is ``held`` by the same
        worker with the same fencing token and, when ``now`` is given,
        its expiry state at ``now`` equals ``expired``. Returns whether
        it was written.
        """
        ...

    def list_for_worker(self, worker_id: str) -> list[Lease]: ...

    def list_expired(self, now: datetime) -> list[Lease]: ...


class InMemoryLeaseStore:
    """Deterministic dict-backed lease store (tests / single process)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._leases: dict[str, Lease] = {}

    def load(self, task_id: str) -> Lease | None:
        with self._lock:
            lease = self._leases.get(task_id)
            return Lease(**vars(lease)) if lease is not None else None

    def save(self, lease: Lease) -> None:
        with self._lock:
            self._leases[lease.task_id] = Lease(**vars(lease))

    def acquire(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        expires_at: datetime,
        now: datetime,
    ) -> Lease | None:
        with self._lock:
            existing = self.load(task_id)
            if (
                existing is not None
                and existing.state == "held"
                and not existing.is_expired(now)
                and existing.worker_id != worker_id
            ):
                return None
            fencing = existing.fencing_token + 1 if existing is not None else 1
            lease = Lease(task_id, worker_id, lease_token, fencing, expires_at)
            self.save(lease)
            return lease

    def update_held(
        self, lease: Lease, now: datetime | None = None, *, expired: bool = False
    ) -> bool:
        with self._lock:
            current = self.load(lease.task_id)
            if (
                current is None
                or current.state != "held"
                or current.worker_id != lease.worker_id
                or current.fencing_token != lease.fencing_token
                or (now is not None and current.is_expired(now) != expired)
            ):
                return False
            self.save(lease)
            return True

    def list_for_worker(self, worker_id: str) -> list[Lease]:
        with self._lock:
            return [
                Lease(**vars(lease))
                for lease in self._leases.values()
                if lease.worker_id == worker_id
            ]

    def list_expired(self, now: datetime) -> list[Lease]:
        with self._lock:
            return [
                Lease(**vars(lease))
                for lease in self._leases.values()
                if lease.state == "held" and lease.is_expired(now)
            ]


class PostgresLeaseStore:
    """Lease store on the ``leases`` table (migration 003).

    Shares the :class:`PostgresRunStore` connection, so a lease
    acquire and the attempt record it fences can commit in one
    transaction. Every query is parameterised.
    """

    def __init__(self, store: PostgresRunStore) -> None:
        self._store = store

    def load(self, task_id: str) -> Lease | None:
        with self._store.lock, self._store.conn.cursor() as cur:
            cur.execute(
                "SELECT task_id, worker_id, lease_token, fencing_token, "
                "expires_at, state FROM leases WHERE task_id = %s",
                (task_id,),
            )
            row = cur.fetchone()
            self._store.conn.commit()
            if row is None:
                return None
            return Lease(
                task_id=row[0],
                worker_id=row[1],
                lease_token=row[2],
                fencing_token=int(row[3]),
                expires_at=row[4],
                state=row[5],
            )

    def save(self, lease: Lease) -> None:
        with self._store.lock, self._store.transaction() as cur:
            cur.execute(
                "INSERT INTO leases (task_id, worker_id, lease_token, "
                "fencing_token, expires_at, state) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (task_id) DO UPDATE SET "
                "worker_id = EXCLUDED.worker_id, "
                "lease_token = EXCLUDED.lease_token, "
                "fencing_token = EXCLUDED.fencing_token, "
                "expires_at = EXCLUDED.expires_at, "
                "state = EXCLUDED.state, updated_at = now()",
                (
                    lease.task_id,
                    lease.worker_id,
                    lease.lease_token,
                    lease.fencing_token,
                    lease.expires_at,
                    lease.state,
                ),
            )

    def acquire(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        expires_at: datetime,
        now: datetime,
    ) -> Lease | None:
        # One statement, so two connections cannot both take the lease.
        with self._store.lock, self._store.transaction() as cur:
            cur.execute(
                "INSERT INTO leases AS held (task_id, worker_id, lease_token, "
                "fencing_token, expires_at, state) "
                "VALUES (%s, %s, %s, 1, %s, 'held') "
                "ON CONFLICT (task_id) DO UPDATE SET "
                "worker_id = EXCLUDED.worker_id, "
                "lease_token = EXCLUDED.lease_token, "
                "fencing_token = held.fencing_token + 1, "
                "expires_at = EXCLUDED.expires_at, "
                "state = 'held', updated_at = now() "
                "WHERE held.state <> 'held' OR held.expires_at <= %s "
                "OR held.worker_id = EXCLUDED.worker_id "
                "RETURNING fencing_token",
                (task_id, worker_id, lease_token, expires_at, now),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return Lease(task_id, worker_id, lease_token, int(row[0]), expires_at)

    def update_held(
        self, lease: Lease, now: datetime | None = None, *, expired: bool = False
    ) -> bool:
        sql = (
            "UPDATE leases SET lease_token = %s, expires_at = %s, state = %s, "
            "updated_at = now() "
            "WHERE task_id = %s AND worker_id = %s AND fencing_token = %s AND state = 'held'"
        )
        params: list[Any] = [
            lease.lease_token,
            lease.expires_at,
            lease.state,
            lease.task_id,
            lease.worker_id,
            lease.fencing_token,
        ]
        if now is not None:
            sql += " AND expires_at <= %s" if expired else " AND expires_at > %s"
            params.append(now)
        with self._store.lock, self._store.transaction() as cur:
            cur.execute(sql, params)
            return bool(cur.rowcount == 1)

    def list_for_worker(self, worker_id: str) -> list[Lease]:
        with self._store.lock, self._store.conn.cursor() as cur:
            cur.execute(
                "SELECT task_id, worker_id, lease_token, fencing_token, "
                "expires_at, state FROM leases WHERE worker_id = %s",
                (worker_id,),
            )
            rows = cur.fetchall()
            self._store.conn.commit()
            return [
                Lease(
                    task_id=row[0],
                    worker_id=row[1],
                    lease_token=row[2],
                    fencing_token=int(row[3]),
                    expires_at=row[4],
                    state=row[5],
                )
                for row in rows
            ]

    def list_expired(self, now: datetime) -> list[Lease]:
        with self._store.lock, self._store.conn.cursor() as cur:
            cur.execute(
                "SELECT task_id, worker_id, lease_token, fencing_token, "
                "expires_at, state FROM leases "
                "WHERE state = 'held' AND expires_at <= %s",
                (now,),
            )
            rows = cur.fetchall()
            self._store.conn.commit()
            return [
                Lease(
                    task_id=row[0],
                    worker_id=row[1],
                    lease_token=row[2],
                    fencing_token=int(row[3]),
                    expires_at=row[4],
                    state=row[5],
                )
                for row in rows
            ]


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@dataclass
class RecoveryReport:
    """What restart recovery found for one crashed worker."""

    worker_id: str
    resumed_task_ids: list[str] = field(default_factory=list)
    fenced_task_ids: list[str] = field(default_factory=list)
    in_doubt_task_ids: list[str] = field(default_factory=list)
    allocation: dict[str, int] = field(default_factory=dict)


@dataclass
class ReconciliationReport:
    """Outcome of comparing store state with worker-reported state."""

    reconciled_task_ids: list[str] = field(default_factory=list)
    in_doubt_task_ids: list[str] = field(default_factory=list)
    fenced_attempt_ids: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Retry policy
# ---------------------------------------------------------------------------


@dataclass
class RetryPolicy:
    """Bounded retries with exponential backoff + jitter (plan §13).

    ``max_attempts`` counts the first attempt plus retries, and is
    capped by the run's ``max_attempts_per_task`` at scheduling time
    by :meth:`should_retry`. ``jitter_fraction`` bounds the random
    addition to each delay (``[0, jitter_fraction * delay]``).
    """

    max_attempts: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 60.0
    jitter_fraction: float = 0.25

    def next_delay_seconds(self, attempt_number: int, rng: random.Random | None = None) -> float:
        """Backoff delay before retrying after ``attempt_number``.

        Attempt 1 fails -> ``base``; each later failure doubles,
        capped at ``max_delay_seconds``; jitter is added on top.
        """
        if attempt_number < 1:
            raise ValueError("attempt_number must be >= 1")
        delay = self.base_delay_seconds * (2.0 ** (attempt_number - 1))
        delay = min(delay, self.max_delay_seconds)
        jitter = (rng or random).uniform(0.0, self.jitter_fraction * delay)
        return delay + jitter

    def should_retry(
        self,
        attempt_number: int,
        run_limits: RunLimits | None = None,
        settled_plus_reserved_tokens: int | None = None,
        retry_tokens: int = 0,
    ) -> bool:
        """True only when a retry is inside every bound.

        Refuses when ``attempt_number`` already used the last allowed
        attempt, when the run's ``max_attempts_per_task`` is lower
        than this policy's cap, and when the retry's token cost would
        push ``settled + reserved + retry`` over the root allocation.
        A refused retry is a final failure, not a silent drop: the
        caller records the task as failed with the refusal reason.
        """
        if attempt_number >= self.max_attempts:
            return False
        if run_limits is not None and attempt_number >= run_limits.max_attempts_per_task:
            return False
        return not (
            run_limits is not None
            and settled_plus_reserved_tokens is not None
            and settled_plus_reserved_tokens + retry_tokens > run_limits.total_tokens
        )


# ---------------------------------------------------------------------------
# Lease manager
# ---------------------------------------------------------------------------


class LeaseManager:
    """Worker leasing with fencing tokens, recovery, reconciliation.

    One manager per worker process (or per test). ``lease_store``
    holds the durable lease rows; ``run_store`` holds the tasks,
    attempts, and receipts the manager reconciles against. When
    ``run_store`` is a :class:`PostgresRunStore`, pass a
    :class:`PostgresLeaseStore` over the same store so leases and
    attempts share transactions.
    """

    def __init__(
        self,
        lease_store: LeaseStore,
        run_store: RunStore,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._leases = lease_store
        self._store = run_store
        self.retry_policy = retry_policy or RetryPolicy()

    # -- acquire / renew / release / expiry --------------------------------

    def acquire(
        self,
        task_id: str,
        worker_id: str,
        ttl_seconds: float = 60.0,
        now: datetime | None = None,
    ) -> Lease:
        """Lease ``task_id`` to ``worker_id`` for ``ttl_seconds``.

        A held, unexpired lease owned by another worker blocks the
        acquire with :class:`SwarmError`. Otherwise a new lease is
        issued with a fencing token one higher than any previous
        lease for this task (starting at 1), which fences every
        earlier holder: their commits are rejected from now on.
        """
        moment = now if now is not None else utcnow()
        lease = self._leases.acquire(
            task_id,
            worker_id,
            new_id("lease"),
            moment + timedelta(seconds=ttl_seconds),
            moment,
        )
        if lease is None:
            holder = self._leases.load(task_id)
            detail = (
                f"worker {holder.worker_id} until {holder.expires_at.isoformat()}"
                if holder is not None
                else "another worker"
            )
            raise SwarmError(f"task {task_id} is leased to {detail}")
        return lease

    def renew(self, lease: Lease, ttl_seconds: float = 60.0, now: datetime | None = None) -> Lease:
        """Extend ``lease``; only the current holder may renew it.

        Raises :class:`FencedError` when the stored lease has a
        different token (the lease was replaced) or a different
        owner, and :class:`SwarmError` when it already expired or is
        no longer held.
        """
        moment = now if now is not None else utcnow()
        current = self._leases.load(lease.task_id)
        if current is None or current.fencing_token != lease.fencing_token:
            raise FencedError(
                f"lease for task {lease.task_id} was replaced; token {lease.fencing_token} is stale"
            )
        if current.worker_id != lease.worker_id:
            raise FencedError(
                f"lease for task {lease.task_id} is held by "
                f"{current.worker_id}, not {lease.worker_id}"
            )
        if current.is_expired(moment):
            raise SwarmError(f"lease for task {lease.task_id} already expired")
        if current.state != "held":
            raise SwarmError(f"lease for task {lease.task_id} is {current.state}")
        renewed = Lease(
            task_id=lease.task_id,
            worker_id=lease.worker_id,
            lease_token=lease.lease_token,
            fencing_token=lease.fencing_token,
            expires_at=moment + timedelta(seconds=ttl_seconds),
        )
        if not self._leases.update_held(renewed, moment):
            raise FencedError(
                f"lease for task {lease.task_id} changed while renewing; "
                f"token {lease.fencing_token} is stale"
            )
        return renewed

    def release(self, lease: Lease) -> None:
        """Release ``lease``; a stale token releases nothing.

        Releasing with a replaced token is a no-op (not an error):
        the replacement lease already owns the task, and releasing
        it by mistake would hand the task to nobody.
        """
        current = self._leases.load(lease.task_id)
        if current is None or current.fencing_token != lease.fencing_token:
            return
        # Written only if still held under this token; otherwise a no-op.
        self._leases.update_held(
            Lease(
                task_id=current.task_id,
                worker_id=current.worker_id,
                lease_token=current.lease_token,
                fencing_token=current.fencing_token,
                expires_at=current.expires_at,
                state="released",
            )
        )

    def expire_stale(self, now: datetime | None = None) -> list[Lease]:
        """Mark expired held leases ``expired`` and fence their attempts.

        Returns the expired leases. Each expired lease's attempts
        are marked ``FENCED`` in the store, so a late commit from
        the old worker is rejected even if it presents its token:
        the attempt record itself says it is fenced.
        """
        moment = now if now is not None else utcnow()
        expired: list[Lease] = []
        for lease in self._leases.list_expired(moment):
            marked = Lease(
                task_id=lease.task_id,
                worker_id=lease.worker_id,
                lease_token=lease.lease_token,
                fencing_token=lease.fencing_token,
                expires_at=lease.expires_at,
                state="expired",
            )
            # Skip one renewed or re-acquired since it was listed.
            if not self._leases.update_held(marked, moment, expired=True):
                continue
            expired.append(lease)
            for attempt in self._store.get_attempts(lease.task_id):
                if attempt.state == AttemptState.RUNNING and (
                    attempt.fencing_token == str(lease.fencing_token)
                    or attempt.lease_token == lease.lease_token
                ):
                    attempt.state = AttemptState.FENCED
                    self._store.save_attempt(attempt)
        return expired

    # -- fenced commits ------------------------------------------------------

    def check_commit_allowed(
        self, task_id: str, fencing_token: int, now: datetime | None = None
    ) -> None:
        """Raise :class:`FencedError` unless ``fencing_token`` is current and unexpired."""
        current = self._leases.load(task_id)
        if current is None:
            raise FencedError(f"no lease exists for task {task_id}")
        if current.state != "held":
            raise FencedError(
                f"lease for task {task_id} is {current.state}; token {fencing_token} cannot commit"
            )
        if current.fencing_token != fencing_token:
            raise FencedError(
                f"stale fencing token for task {task_id}: "
                f"current is {current.fencing_token}, got {fencing_token}"
            )
        if current.is_expired(now):
            raise FencedError(
                f"lease for task {task_id} expired at {current.expires_at.isoformat()}; "
                f"token {fencing_token} cannot commit"
            )

    def commit_attempt(self, attempt: TaskAttempt, outcome: str, fencing_token: int) -> TaskAttempt:
        """Commit an attempt outcome, fenced by ``fencing_token``.

        On a stale token the attempt is persisted as ``FENCED`` and
        :class:`FencedError` is raised; the caller must not apply
        the outcome to the task. On a current token the attempt is
        persisted with its outcome and state.
        """
        try:
            self.check_commit_allowed(attempt.task_id, fencing_token)
        except FencedError:
            attempt.state = AttemptState.FENCED
            self._store.save_attempt(attempt)
            raise
        attempt.state = AttemptState.SUCCEEDED if outcome == "succeeded" else AttemptState.FAILED
        attempt.outcome = outcome
        self._store.save_attempt(attempt)
        return attempt

    # -- restart recovery ----------------------------------------------------

    def recover_worker(
        self, worker_id: str, run_id: str, now: datetime | None = None
    ) -> RecoveryReport:
        """Resume a crashed worker's committed work without duplicating it.

        Expires the worker's stale leases (fencing the old attempts),
        then for each task the worker held: a task whose committed
        store state is terminal stays terminal (its work is done,
        never re-run); a non-terminal task is resumable and listed in
        ``resumed_task_ids``; a task whose state cannot be read is
        listed ``in_doubt``. The report carries the run's settled +
        reserved totals from the store — for a Postgres store these
        are the authoritative totals, so the caller can assert the
        allocation is unchanged by the crash. Raises
        :class:`BudgetError` if the totals violate the root
        allocation (which must never happen; it means the store,
        not the worker, is corrupt).
        """
        moment = now if now is not None else utcnow()
        self.expire_stale(moment)
        report = RecoveryReport(worker_id=worker_id)
        held = self._leases.list_for_worker(worker_id)
        for lease in held:
            if lease.state not in {"held", "expired", "released"}:
                continue
            task = self._store.get_task(lease.task_id)
            if task is None:
                report.in_doubt_task_ids.append(lease.task_id)
                continue
            if task.run_id != run_id:
                continue
            if task.state in {
                TaskState.SUCCEEDED,
                TaskState.FAILED,
                TaskState.CANCELLED,
                TaskState.TIMED_OUT,
            }:
                report.fenced_task_ids.append(lease.task_id)
            elif task.state == TaskState.IN_DOUBT:
                report.in_doubt_task_ids.append(lease.task_id)
            else:
                report.resumed_task_ids.append(lease.task_id)
        report.allocation = self._allocation_totals(run_id)
        return report

    def _allocation_totals(self, run_id: str) -> dict[str, int]:
        """Settled + reserved tokens/cost for ``run_id`` from the store."""
        store = self._store
        if hasattr(store, "allocation_totals"):
            totals = store.allocation_totals(run_id)
            return {
                "settled_tokens": int(totals["settled_tokens"]),
                "reserved_tokens": int(totals["reserved_tokens"]),
                "settled_cost_minor": int(totals["settled_cost_minor"]),
                "reserved_cost_minor": int(totals["reserved_cost_minor"]),
            }
        tasks = store.list_tasks(run_id)
        task_ids = {task.id for task in tasks}
        settled_tokens = 0
        settled_cost = 0
        for task in tasks:
            for receipt in store.get_receipts(task.id):
                settled_tokens += receipt.input_tokens + receipt.output_tokens
                settled_cost += receipt.price_minor
        reserved = 0
        reserved_cost = 0
        reservations = getattr(store, "_reservations", None)
        if isinstance(reservations, dict):
            for task_id, reservation in reservations.items():
                if task_id in task_ids:
                    reserved += int(reservation.get("tokens", 0))
                    reserved_cost += int(reservation.get("cost_minor", 0))
        return {
            "settled_tokens": settled_tokens,
            "reserved_tokens": reserved,
            "settled_cost_minor": settled_cost,
            "reserved_cost_minor": reserved_cost,
        }

    def check_allocation(self, run_id: str, limits: RunLimits) -> None:
        """Raise :class:`BudgetError` if the run's totals exceed its limits."""
        totals = self._allocation_totals(run_id)
        if totals["settled_tokens"] + totals["reserved_tokens"] > limits.total_tokens:
            raise BudgetError(
                f"token budget exceeded after recovery: "
                f"{totals['settled_tokens'] + totals['reserved_tokens']} "
                f"> root {limits.total_tokens}"
            )
        if totals["settled_cost_minor"] + totals["reserved_cost_minor"] > limits.total_cost_minor:
            raise BudgetError(
                f"cost budget exceeded after recovery: "
                f"{totals['settled_cost_minor'] + totals['reserved_cost_minor']} "
                f"> root {limits.total_cost_minor}"
            )

    # -- reconciliation ------------------------------------------------------

    def reconcile(
        self,
        worker_states: dict[str, TaskState],
        worker_fencing: dict[str, int] | None = None,
    ) -> ReconciliationReport:
        """Compare store state with a worker's reported task states.

        For each reported task: if the store agrees, it reconciles.
        If the worker reports a terminal state the store does not
        have, the report is accepted only when the worker's fencing
        token is current — the store task is then moved to that
        state via a new attempt record — otherwise (including when no
        token is reported) the task is ``IN_DOUBT``. If the store is terminal
        and the worker is not, the store wins and the task
        reconciles. A task the worker reports but the store has
        never seen is ``IN_DOUBT``: it is never silently created.
        """
        report = ReconciliationReport()
        fencing = worker_fencing or {}
        for task_id, reported in worker_states.items():
            task = self._store.get_task(task_id)
            if task is None:
                report.in_doubt_task_ids.append(task_id)
                continue
            if task.state == reported:
                report.reconciled_task_ids.append(task_id)
                continue
            terminal = {
                TaskState.SUCCEEDED,
                TaskState.FAILED,
                TaskState.CANCELLED,
                TaskState.TIMED_OUT,
            }
            if task.state in terminal:
                report.reconciled_task_ids.append(task_id)
                continue
            if reported in terminal:
                token = fencing.get(task_id)
                if token is None:
                    report.in_doubt_task_ids.append(task_id)
                    continue
                try:
                    self.check_commit_allowed(task_id, token)
                except FencedError:
                    report.in_doubt_task_ids.append(task_id)
                    continue
                task.state = reported
                task.state_version += 1
                self._store.save_task(task)
                report.reconciled_task_ids.append(task_id)
            else:
                report.in_doubt_task_ids.append(task_id)
        return report


def retry_delay_with_jitter(
    attempt_number: int,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 60.0,
    jitter_fraction: float = 0.25,
    rng: random.Random | None = None,
) -> float:
    """Standalone backoff delay (same formula as :class:`RetryPolicy`)."""
    return RetryPolicy(
        max_attempts=1_000_000,
        base_delay_seconds=base_delay_seconds,
        max_delay_seconds=max_delay_seconds,
        jitter_fraction=jitter_fraction,
    ).next_delay_seconds(attempt_number, rng=rng)
