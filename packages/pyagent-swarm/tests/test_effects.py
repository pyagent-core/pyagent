"""Tests for pyagent_swarm.effects (Phase 3, plan section 13).

Acceptance-gate test (plan section 17, Phase 3): an unknown
external effect is not repeated — a second dispatch attempt for
the same operation ID is refused and the intent stays IN_DOUBT.
"""

from __future__ import annotations

import pytest

from pyagent_swarm.contracts import (
    EffectStatus,
    IdempotencyConflict,
    UsageReceipt,
)
from pyagent_swarm.effects import (
    EffectInDoubtError,
    EffectTracker,
)
from pyagent_swarm.storage import InMemoryRunStore


def _tracker():
    return EffectTracker(InMemoryRunStore())


def test_register_is_idempotent_for_same_digest() -> None:
    tracker = _tracker()
    first = tracker.register(
        "op_1", "task_1", {"amount": 10, "to": "vendor"}, "https://pay.example"
    )
    second = tracker.register(
        "op_1", "task_1", {"to": "vendor", "amount": 10}, "https://pay.example"
    )
    assert second.id == first.id
    assert second.input_digest == first.input_digest
    assert second.status == EffectStatus.PENDING


def test_register_conflicts_on_different_digest() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    with pytest.raises(IdempotencyConflict):
        tracker.register("op_1", "task_1", {"amount": 20}, "https://pay.example")


def test_dispatch_with_evidence_settles_acknowledged() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    calls: list[str] = []

    def dispatch(intent):
        calls.append(intent.operation_id)
        return "receipt-123"

    settled = tracker.dispatch("op_1", dispatch)
    assert settled.status == EffectStatus.ACKNOWLEDGED
    assert settled.result == "receipt-123"
    assert calls == ["op_1"]


def test_dispatch_twice_is_refused() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    tracker.dispatch("op_1", lambda intent: "receipt-123")
    with pytest.raises(EffectInDoubtError, match="must not be dispatched again"):
        tracker.dispatch("op_1", lambda intent: "receipt-999")


def test_unknown_external_effect_is_not_repeated() -> None:
    """Acceptance gate: unknown external effect is not repeated.

    Dispatch raises (destination unreachable, outcome unknown):
    the intent enters IN_DOUBT, and a second dispatch attempt for
    the same operation ID is refused and the intent stays IN_DOUBT.
    """
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    calls: list[str] = []

    def flaky_dispatch(intent):
        calls.append(intent.operation_id)
        raise ConnectionError("destination unreachable")

    with pytest.raises(EffectInDoubtError, match="IN_DOUBT"):
        tracker.dispatch("op_1", flaky_dispatch)
    assert calls == ["op_1"]
    intent = tracker.get("op_1")
    assert intent is not None and intent.status == EffectStatus.IN_DOUBT
    with pytest.raises(EffectInDoubtError, match="must not be dispatched again"):
        tracker.dispatch("op_1", lambda intent: "receipt-999")
    assert calls == ["op_1"]  # destination was never called a second time
    assert tracker.get("op_1").status == EffectStatus.IN_DOUBT
    assert tracker.list_in_doubt("task_1")[0].operation_id == "op_1"


def test_dispatch_without_evidence_enters_in_doubt() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    with pytest.raises(EffectInDoubtError, match="no destination evidence"):
        tracker.dispatch("op_1", lambda intent: None)
    assert tracker.get("op_1").status == EffectStatus.IN_DOUBT


def test_settle_from_evidence_after_lost_acknowledgement() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    # Dispatch recorded, but the acknowledgement was lost in transit:
    # simulate by marking DISPATCHED through a no-evidence path is
    # IN_DOUBT, so instead settle a still-pending intent from a
    # destination query that proves the effect landed.
    settled = tracker.settle_from_evidence("op_1", "query: receipt-123 found")
    assert settled.status == EffectStatus.ACKNOWLEDGED


def test_settle_from_evidence_refuses_in_doubt() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    with pytest.raises(EffectInDoubtError):
        tracker.dispatch("op_1", lambda intent: None)
    with pytest.raises(EffectInDoubtError, match="resolve it explicitly"):
        tracker.settle_from_evidence("op_1", "receipt-123")


def test_resolve_in_doubt_requires_authorization_and_evidence() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    with pytest.raises(EffectInDoubtError):
        tracker.dispatch("op_1", lambda intent: None)
    with pytest.raises(ValueError, match="authorization_ref"):
        tracker.resolve_in_doubt(
            "op_1", EffectStatus.ACKNOWLEDGED, "", "receipt-123"
        )
    with pytest.raises(ValueError, match="evidence"):
        tracker.resolve_in_doubt(
            "op_1", EffectStatus.ACKNOWLEDGED, "auth-1", ""
        )
    with pytest.raises(ValueError, match="cannot resolve"):
        tracker.resolve_in_doubt(
            "op_1", EffectStatus.PENDING, "auth-1", "receipt-123"
        )
    resolution = tracker.resolve_in_doubt(
        "op_1", EffectStatus.ACKNOWLEDGED, "auth-1", "receipt-123 confirmed"
    )
    assert resolution.decision == EffectStatus.ACKNOWLEDGED
    assert tracker.get("op_1").status == EffectStatus.ACKNOWLEDGED
    assert tracker.audit_log() == [resolution]
    # Resolving again is refused: it is no longer IN_DOUBT.
    with pytest.raises(EffectInDoubtError):
        tracker.resolve_in_doubt(
            "op_1", EffectStatus.FAILED, "auth-2", "later evidence"
        )


def test_resolve_in_doubt_to_compensated() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    with pytest.raises(EffectInDoubtError):
        tracker.dispatch("op_1", lambda intent: None)
    tracker.resolve_in_doubt(
        "op_1", EffectStatus.COMPENSATED, "auth-9", "refund issued ref-7"
    )
    assert tracker.get("op_1").status == EffectStatus.COMPENSATED


def test_failed_with_evidence_may_be_dispatched_again() -> None:
    tracker = _tracker()
    tracker.register("op_1", "task_1", {"amount": 10}, "https://pay.example")
    tracker.mark_failed_with_evidence("op_1", "destination rejected: no such account")
    assert tracker.get("op_1").status == EffectStatus.FAILED
    settled = tracker.dispatch("op_1", lambda intent: "receipt-456")
    assert settled.status == EffectStatus.ACKNOWLEDGED


def test_settle_usage_is_idempotent() -> None:
    store = InMemoryRunStore()
    tracker = EffectTracker(store)
    receipt = UsageReceipt(
        id="receipt_1", task_id="task_1", input_tokens=10,
        output_tokens=5, price_minor=42,
    )
    settled = tracker.settle_usage(receipt)
    assert settled.settlement_status.value == "settled"
    again = tracker.settle_usage(receipt)
    assert again.settlement_status.value == "settled"
    assert len(store.get_receipts("task_1")) == 1
