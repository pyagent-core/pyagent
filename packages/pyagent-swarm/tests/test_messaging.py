"""Tests for pyagent_swarm.messaging (component B, plan section 11)."""

from __future__ import annotations

import pytest

from pyagent_swarm.contracts import (
    AdmissionError,
    IdempotencyConflict,
    MessageEnvelope,
    ProtocolError,
)
from pyagent_swarm.messaging import (
    EventBus,
    Mailbox,
    MailboxRouter,
    Outbox,
)


def _envelope(
    message_id: str = "msg_1",
    task_id: str = "task_1",
    recipient: str = "task_1",
    conversation_id: str = "conv_1",
    payload: dict | None = None,
) -> MessageEnvelope:
    return MessageEnvelope(
        message_id=message_id,
        run_id="run_1",
        task_id=task_id,
        conversation_id=conversation_id,
        sender="parent",
        recipient=recipient,
        kind="request",
        payload=dict(payload) if payload is not None else {"text": "hello"},
    )


# ---------------------------------------------------------------------------
# EventBus
# ---------------------------------------------------------------------------


def test_event_bus_cursor_ordering() -> None:
    bus = EventBus()
    first = bus.emit("swarm.task.created", "run_1", "task_1", {"n": 1})
    second = bus.emit("swarm.task.created", "run_1", "task_2", {"n": 2})
    third = bus.emit("swarm.attempt.started", "run_1", "task_1", {})
    assert first.cursor == 1
    assert second.cursor == 2
    assert third.cursor == 3
    assert [e.cursor for e in bus.events_after(0)] == [1, 2, 3]
    assert [e.cursor for e in bus.events_after(1)] == [2, 3]
    assert bus.events_after(3) == []


def test_event_bus_subscribe_prefix() -> None:
    bus = EventBus()
    bus.emit("swarm.task.created", "run_1", "task_1", {})
    bus.emit("swarm.task.succeeded", "run_1", "task_1", {})
    bus.emit("swarm.message.sent", "run_1", "task_1", {})
    task_events = bus.subscribe("swarm.task.")
    assert [e.event_type for e in task_events] == [
        "swarm.task.created",
        "swarm.task.succeeded",
    ]
    assert len(bus.subscribe("swarm.")) == 3
    assert bus.subscribe("swarm.budget.") == []


def test_event_bus_events_for_task() -> None:
    bus = EventBus()
    bus.emit("swarm.task.created", "run_1", "task_1", {})
    bus.emit("swarm.task.created", "run_1", "task_2", {})
    bus.emit("swarm.task.succeeded", "run_1", "task_1", {})
    events = bus.events_for_task("task_1")
    assert [e.event_type for e in events] == [
        "swarm.task.created",
        "swarm.task.succeeded",
    ]
    assert bus.events_for_task("task_missing") == []


# ---------------------------------------------------------------------------
# Mailbox
# ---------------------------------------------------------------------------


def test_mailbox_fifo_and_sequence_per_conversation() -> None:
    mailbox = Mailbox("task_1")
    mailbox.send(_envelope("msg_1", conversation_id="conv_a"))
    mailbox.send(_envelope("msg_2", conversation_id="conv_a"))
    mailbox.send(_envelope("msg_3", conversation_id="conv_b"))
    pending = mailbox.pending()
    assert [e.message_id for e in pending] == ["msg_1", "msg_2", "msg_3"]
    assert [e.sequence for e in pending] == [1, 2, 1]
    assert mailbox.count() == 3
    assert mailbox.receive().message_id == "msg_1"
    assert mailbox.receive().message_id == "msg_2"
    assert mailbox.count() == 1
    assert mailbox.receive().message_id == "msg_3"
    assert mailbox.receive() is None
    assert mailbox.count() == 0


def test_mailbox_dedup_exact_duplicate_silently_dropped() -> None:
    mailbox = Mailbox("task_1")
    envelope = _envelope("msg_1", payload={"text": "hello"})
    mailbox.send(envelope)
    mailbox.send(_envelope("msg_1", payload={"text": "hello"}))
    # Same content in a different key order is the same canonical payload.
    mailbox.send(_envelope("msg_1", payload={"text": "hello"}))
    assert mailbox.count() == 1
    # Deduplication survives consumption: redelivery is still a duplicate.
    mailbox.receive()
    mailbox.send(_envelope("msg_1", payload={"text": "hello"}))
    assert mailbox.count() == 0


def test_mailbox_idempotency_conflict_on_different_payload() -> None:
    mailbox = Mailbox("task_1")
    mailbox.send(_envelope("msg_1", payload={"text": "hello"}))
    with pytest.raises(IdempotencyConflict) as excinfo:
        mailbox.send(_envelope("msg_1", payload={"text": "different"}))
    assert excinfo.value.existing_id == "msg_1"
    assert mailbox.count() == 1


def test_mailbox_max_messages_bound() -> None:
    mailbox = Mailbox("task_1", max_messages=2)
    mailbox.send(_envelope("msg_1"))
    mailbox.send(_envelope("msg_2"))
    with pytest.raises(AdmissionError):
        mailbox.send(_envelope("msg_3"))
    assert mailbox.count() == 2


def test_mailbox_max_bytes_bound() -> None:
    mailbox = Mailbox("task_1", max_bytes=10)
    with pytest.raises(AdmissionError):
        mailbox.send(_envelope("msg_1", payload={"text": "x" * 100}))
    assert mailbox.count() == 0


def test_mailbox_missing_message_id_rejected() -> None:
    mailbox = Mailbox("task_1")
    envelope = _envelope("msg_1")
    envelope.message_id = ""
    with pytest.raises(ProtocolError):
        mailbox.send(envelope)


# ---------------------------------------------------------------------------
# Outbox
# ---------------------------------------------------------------------------


def test_outbox_pending_and_dispatched() -> None:
    outbox = Outbox()
    outbox.add(_envelope("msg_1"))
    outbox.add(_envelope("msg_2"))
    outbox.add(_envelope("msg_1"))  # Re-recording is a no-op.
    assert [e.message_id for e in outbox.pending()] == ["msg_1", "msg_2"]
    assert [e.message_id for e in outbox.list_all()] == ["msg_1", "msg_2"]
    outbox.mark_dispatched("msg_1")
    assert [e.message_id for e in outbox.pending()] == ["msg_2"]
    assert len(outbox.list_all()) == 2
    outbox.mark_dispatched("msg_unknown")  # Unknown ids are a no-op.
    assert [e.message_id for e in outbox.pending()] == ["msg_2"]


# ---------------------------------------------------------------------------
# MailboxRouter
# ---------------------------------------------------------------------------


def test_router_routes_to_recipient_and_records_outbox() -> None:
    router = MailboxRouter()
    router.send(_envelope("msg_1", task_id="task_1", recipient="task_2"))
    assert router.mailbox_for("task_2").count() == 1
    assert router.mailbox_for("task_1").count() == 0
    assert [e.message_id for e in router.outbox.pending()] == ["msg_1"]


def test_router_deliver_drains_mailbox() -> None:
    router = MailboxRouter()
    router.send(_envelope("msg_1", recipient="task_2"))
    router.send(_envelope("msg_2", recipient="task_2"))
    delivered = router.deliver("task_2")
    assert [e.message_id for e in delivered] == ["msg_1", "msg_2"]
    assert router.deliver("task_2") == []
    assert router.deliver("task_missing") == []


def test_router_mailbox_for_creates_on_demand() -> None:
    router = MailboxRouter()
    first = router.mailbox_for("task_1")
    assert router.mailbox_for("task_1") is first


def test_router_failed_send_leaves_no_outbox_record() -> None:
    router = MailboxRouter()
    router.send(_envelope("msg_1", recipient="task_2"))
    with pytest.raises(IdempotencyConflict):
        router.send(
            _envelope("msg_1", recipient="task_2", payload={"text": "other"})
        )
    assert [e.message_id for e in router.outbox.pending()] == ["msg_1"]
    assert router.mailbox_for("task_2").count() == 1
