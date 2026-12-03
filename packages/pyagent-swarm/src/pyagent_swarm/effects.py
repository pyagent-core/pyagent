"""Effect-intent tracking: stable operation IDs, dispatch-then-settle.

Implements plan section 13 (external effects) and the Phase 3
acceptance gate (plan section 17): an external effect whose outcome
cannot be established must NEVER be repeated automatically.

Rules, enforced by :class:`EffectTracker`:

1.  Every logical operation has a stable ``operation_id`` and a
    canonical input digest (``canonical_digest`` of the operation's
    input payload). The intent is recorded in the store *before*
    anything is dispatched.
2.  Registering an ``operation_id`` that already exists with a
    *different* digest raises :class:`IdempotencyConflict` — the
    same idempotency key with a different payload is a conflict,
    never a second execution.
3.  Registering the same ``operation_id`` with the *same* digest
    returns the existing intent: a redispatch is a no-op, not a
    second execution.
4.  Dispatch moves ``PENDING -> DISPATCHED`` and calls the
    destination exactly once per registration. Settlement happens
    only from destination evidence
    (:meth:`EffectTracker.settle_from_evidence`): the destination's
    acknowledgement, receipt, or query result.
5.  If dispatch raises, or returns without evidence, and the
    destination cannot confirm whether the effect happened, the
    intent enters ``IN_DOUBT``. A second dispatch for an
    ``IN_DOUBT`` (or ``ACKNOWLEDGED`` / ``COMPENSATED``) operation
    is refused with :class:`EffectInDoubtError` — the tracker will
    not repeat work it cannot prove did not happen.
6.  Leaving ``IN_DOUBT`` requires an explicit, authorized decision
    (:meth:`EffectTracker.resolve_in_doubt`): a human or authorized
    reconciler supplies an ``authorization_ref`` and destination
    evidence, and the intent becomes ``ACKNOWLEDGED`` (it happened),
    ``FAILED`` (destination evidence proves it did not happen), or
    ``COMPENSATED`` (a compensation ran under its own
    authorization). Every resolution is recorded in the audit log
    the tracker keeps and returns from :meth:`audit_log`.

Usage settlement: :meth:`EffectTracker.settle_usage` marks a
:class:`UsageReceipt` settled and, when the store is a
:class:`PostgresRunStore` with an open reservation for the task,
moves the reservation to settled atomically via
``settle_reservation``; otherwise it records the receipt and the
caller releases the reservation. Settled usage is never counted
twice: a receipt id that is already settled is returned unchanged.

Standard library only. Python 3.11+.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .contracts import (
    EffectIntent,
    EffectStatus,
    IdempotencyConflict,
    SettlementStatus,
    SwarmError,
    UsageReceipt,
    canonical_digest,
    utcnow,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from .storage import RunStore

__all__ = [
    "EffectInDoubtError",
    "EffectTracker",
    "Resolution",
]


class EffectInDoubtError(SwarmError):
    """A dispatch was refused because the effect's outcome is unknown.

    The operation is ``IN_DOUBT`` (or already settled): repeating it
    automatically could execute an irreversible external effect
    twice. Resolve it explicitly via
    :meth:`EffectTracker.resolve_in_doubt`.
    """


@dataclass
class Resolution:
    """An explicit, authorized decision resolving an ``IN_DOUBT`` effect."""

    operation_id: str
    decision: EffectStatus
    authorization_ref: str
    evidence: str
    resolved_at: str = field(default_factory=lambda: utcnow().isoformat())


class EffectTracker:
    """Tracks effect intents in a :class:`RunStore` (plan §13).

    The tracker is the only writer of effect intents for its tasks:
    register, dispatch, settle, and resolve all go through it, so
    the store always holds the authoritative status.
    """

    def __init__(self, store: RunStore) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._audit: list[Resolution] = []
        # Operation-id index for stores without a native lookup
        # (InMemory/Sqlite). The tracker is the only writer of
        # effect intents, so this index stays authoritative there;
        # a PostgresRunStore answers from its indexed table instead.
        self._by_operation: dict[str, EffectIntent] = {}

    # -- registration ------------------------------------------------------

    def register(
        self,
        operation_id: str,
        task_id: str,
        input_payload: dict[str, Any],
        destination: str,
        authorization_ref: str = "",
    ) -> EffectIntent:
        """Record an intent before dispatch; idempotent per operation.

        The input digest is ``canonical_digest(input_payload)``.
        Same ``operation_id`` + same digest returns the existing
        intent; same id with a different digest raises
        :class:`IdempotencyConflict`.
        """
        if not operation_id:
            raise ValueError("operation_id must be non-empty")
        digest = canonical_digest(input_payload)
        with self._lock:
            existing = self._find_by_operation(operation_id)
            if existing is not None:
                if existing.input_digest != digest:
                    raise IdempotencyConflict(
                        existing.id,
                        f"operation {operation_id} already registered "
                        f"with a different input digest",
                    )
                return existing
            intent = EffectIntent(
                id=f"effect_{operation_id}",
                operation_id=operation_id,
                task_id=task_id,
                input_digest=digest,
                authorization_ref=authorization_ref,
                status=EffectStatus.PENDING,
                destination=destination,
            )
            self._save(intent)
            return intent

    def _find_by_operation(self, operation_id: str) -> EffectIntent | None:
        store = self._store
        lookup = getattr(store, "get_effect_by_operation", None)
        if lookup is not None:
            found: EffectIntent | None = lookup(operation_id)
            return found
        return self._by_operation.get(operation_id)

    def _save(self, intent: EffectIntent) -> None:
        self._store.save_effect(intent)
        self._by_operation[intent.operation_id] = intent

    def get(self, operation_id: str) -> EffectIntent | None:
        """Return the intent for ``operation_id``, if one is recorded."""
        with self._lock:
            return self._find_by_operation(operation_id)

    # -- dispatch / settle ---------------------------------------------------

    def dispatch(
        self,
        operation_id: str,
        dispatch_fn: Callable[[EffectIntent], str | None],
    ) -> EffectIntent:
        """Dispatch a ``PENDING`` intent exactly once.

        Marks the intent ``DISPATCHED`` in the store *before* calling
        ``dispatch_fn`` (so a crash mid-dispatch leaves a dispatched
        record to reconcile, not a silent gap), then calls the
        destination. ``dispatch_fn`` returns destination evidence
        (an acknowledgement or receipt id) or ``None`` when the
        destination gave no evidence.

        - Evidence returned: the intent is settled
          ``ACKNOWLEDGED`` with the evidence as its result.
        - ``dispatch_fn`` raises, or returns no evidence: the
          outcome is unknown, so the intent enters ``IN_DOUBT``
          and the original error (if any) is re-raised wrapped in
          :class:`EffectInDoubtError` — the caller learns the
          effect is uncertain, not that it failed.
        - Any other status (``DISPATCHED`` without a known outcome,
          ``IN_DOUBT``, ``ACKNOWLEDGED``, ``COMPENSATED``):
          refused with :class:`EffectInDoubtError` and the stored
          status is unchanged. A ``FAILED`` intent (destination
          evidence proved non-execution) may be dispatched again:
          that is a fresh attempt at an effect known not to have
          happened, and it reuses the same operation id.
        """
        with self._lock:
            intent = self._find_by_operation(operation_id)
            if intent is None:
                raise SwarmError(f"no effect intent for operation {operation_id}")
            if intent.status == EffectStatus.FAILED:
                intent.status = EffectStatus.PENDING
            elif intent.status != EffectStatus.PENDING:
                raise EffectInDoubtError(
                    f"operation {operation_id} is {intent.status.value}; "
                    f"it must not be dispatched again automatically"
                )
            intent.status = EffectStatus.DISPATCHED
            self._save(intent)
        try:
            evidence = dispatch_fn(intent)
        except Exception as exc:
            self._mark_in_doubt(operation_id, f"dispatch raised: {exc}")
            raise EffectInDoubtError(
                f"operation {operation_id} outcome unknown after dispatch "
                f"failure; entered IN_DOUBT and must not be retried "
                f"automatically: {exc}"
            ) from exc
        with self._lock:
            current = self._find_by_operation(operation_id)
            if current is None:  # pragma: no cover - store lost the intent
                raise SwarmError(f"effect intent for {operation_id} vanished")
            if evidence:
                current.status = EffectStatus.ACKNOWLEDGED
                current.result = str(evidence)
                self._save(current)
                return current
            current.status = EffectStatus.IN_DOUBT
            current.result = "dispatch returned no destination evidence"
            self._save(current)
            raise EffectInDoubtError(
                f"operation {operation_id} produced no destination evidence; "
                f"entered IN_DOUBT and must not be retried automatically"
            )

    def settle_from_evidence(
        self, operation_id: str, evidence: str
    ) -> EffectIntent:
        """Settle a ``DISPATCHED`` intent from destination evidence.

        Used when the acknowledgement arrives after dispatch (for
        example, on reconciliation after a lost acknowledgement):
        the destination's evidence — a receipt id, a query result
        proving the effect landed — moves the intent to
        ``ACKNOWLEDGED``. Refuses ``IN_DOUBT`` intents: those need
        :meth:`resolve_in_doubt`, not a quiet settle.
        """
        with self._lock:
            intent = self._find_by_operation(operation_id)
            if intent is None:
                raise SwarmError(f"no effect intent for operation {operation_id}")
            if intent.status == EffectStatus.IN_DOUBT:
                raise EffectInDoubtError(
                    f"operation {operation_id} is IN_DOUBT; resolve it "
                    f"explicitly via resolve_in_doubt"
                )
            if intent.status not in {EffectStatus.DISPATCHED, EffectStatus.PENDING}:
                raise EffectInDoubtError(
                    f"operation {operation_id} is {intent.status.value}; "
                    f"cannot settle from evidence"
                )
            intent.status = EffectStatus.ACKNOWLEDGED
            intent.result = str(evidence)
            self._save(intent)
            return intent

    def mark_failed_with_evidence(
        self, operation_id: str, evidence: str
    ) -> EffectIntent:
        """Record destination evidence that the effect did NOT happen.

        Only destination evidence — a rejection, a "not found" query
        result — may move an intent to ``FAILED``. A failed intent
        may be dispatched again under the same operation id, because
        the effect is known not to have happened.
        """
        with self._lock:
            intent = self._find_by_operation(operation_id)
            if intent is None:
                raise SwarmError(f"no effect intent for operation {operation_id}")
            if intent.status == EffectStatus.IN_DOUBT:
                raise EffectInDoubtError(
                    f"operation {operation_id} is IN_DOUBT; resolve it "
                    f"explicitly via resolve_in_doubt"
                )
            intent.status = EffectStatus.FAILED
            intent.result = str(evidence)
            self._save(intent)
            return intent

    def _mark_in_doubt(self, operation_id: str, reason: str) -> None:
        with self._lock:
            intent = self._find_by_operation(operation_id)
            if intent is not None:
                intent.status = EffectStatus.IN_DOUBT
                intent.result = reason
                self._save(intent)

    # -- explicit resolution -------------------------------------------------

    def resolve_in_doubt(
        self,
        operation_id: str,
        decision: EffectStatus,
        authorization_ref: str,
        evidence: str,
    ) -> Resolution:
        """Resolve an ``IN_DOUBT`` intent by explicit authorized decision.

        ``decision`` must be ``ACKNOWLEDGED`` (destination evidence
        proves the effect happened), ``FAILED`` (evidence proves it
        did not), or ``COMPENSATED`` (a compensation ran under its
        own authorization). ``authorization_ref`` must be non-empty:
        an anonymous resolution is refused. The resolution is
        recorded in the audit log and the intent's status is updated
        in the store. Resolving a non-``IN_DOUBT`` intent raises.
        """
        if decision not in {
            EffectStatus.ACKNOWLEDGED,
            EffectStatus.FAILED,
            EffectStatus.COMPENSATED,
        }:
            raise ValueError(
                f"cannot resolve IN_DOUBT to {decision.value}; use "
                f"acknowledged, failed, or compensated"
            )
        if not authorization_ref:
            raise ValueError("resolve_in_doubt requires an authorization_ref")
        if not evidence:
            raise ValueError("resolve_in_doubt requires destination evidence")
        with self._lock:
            intent = self._find_by_operation(operation_id)
            if intent is None:
                raise SwarmError(f"no effect intent for operation {operation_id}")
            if intent.status != EffectStatus.IN_DOUBT:
                raise EffectInDoubtError(
                    f"operation {operation_id} is {intent.status.value}, "
                    f"not IN_DOUBT; nothing to resolve"
                )
            intent.status = decision
            intent.result = str(evidence)
            intent.authorization_ref = authorization_ref
            self._save(intent)
            resolution = Resolution(
                operation_id=operation_id,
                decision=decision,
                authorization_ref=authorization_ref,
                evidence=str(evidence),
            )
            self._audit.append(resolution)
            return resolution

    def audit_log(self) -> list[Resolution]:
        """Resolutions recorded by this tracker, in order."""
        with self._lock:
            return list(self._audit)

    # -- usage settlement ------------------------------------------------------

    def settle_usage(
        self, receipt: UsageReceipt, run_id: str = ""
    ) -> UsageReceipt:
        """Mark a usage receipt settled, moving its reservation with it.

        A receipt that is already settled is returned unchanged (no
        double counting). On a :class:`PostgresRunStore` the receipt
        and the reservation release happen in one transaction via
        ``settle_reservation``; on other stores the receipt is
        recorded settled and the caller releases the reservation.
        """
        with self._lock:
            existing = [
                item
                for item in self._store.get_receipts(receipt.task_id)
                if item.id == receipt.id
            ]
            if existing and existing[0].settlement_status == SettlementStatus.SETTLED:
                return existing[0]
            receipt.settlement_status = SettlementStatus.SETTLED
            store = self._store
            settle = getattr(store, "settle_reservation", None)
            if settle is not None and run_id:
                settle(run_id, receipt.task_id, receipt)
            else:
                self._store.save_receipt(receipt)
            return receipt

    def list_in_doubt(self, task_id: str) -> list[EffectIntent]:
        """Effect intents for ``task_id`` currently ``IN_DOUBT``."""
        return [
            intent
            for intent in self._store.get_effects(task_id)
            if intent.status == EffectStatus.IN_DOUBT
        ]
