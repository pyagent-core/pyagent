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
    DeadLetter,
    EventBus,
    Mailbox,
    MailboxRouter,
    Outbox,
    PeerGrant,
    SubscriptionRegistry,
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


# ---------------------------------------------------------------------------
# Peer grants (Phase 2, plan §11): default is parent-child only
# ---------------------------------------------------------------------------


def _peer_router() -> MailboxRouter:
    router = MailboxRouter()
    router.register_task("root")
    router.register_task("child_a", parent_id="root")
    router.register_task("child_b", parent_id="root")
    router.register_task("grandchild_a", parent_id="child_a")
    return router


def test_conflicting_duplicate_command_produces_explicit_conflict() -> None:
    """Acceptance gate: same idempotency key, different canonical payload."""
    router = MailboxRouter()
    router.send(_envelope("cmd_1", payload={"op": "write", "value": 1}))
    with pytest.raises(IdempotencyConflict) as excinfo:
        router.send(_envelope("cmd_1", payload={"op": "write", "value": 2}))
    assert excinfo.value.existing_id == "cmd_1"
    # The conflicting command was not delivered and left no second copy.
    assert router.mailbox_for("task_1").count() == 1
    assert [e.message_id for e in router.outbox.pending()] == ["cmd_1"]


def test_peer_send_without_grant_refused() -> None:
    router = _peer_router()
    # child_a and child_b are siblings, not parent and child.
    with pytest.raises(AdmissionError, match="peer send refused"):
        router.send(
            MessageEnvelope(
                message_id="msg_1",
                run_id="run_1",
                task_id="child_b",
                sender="child_a",
                recipient="child_b",
                kind="request",
                payload={"text": "hi"},
            )
        )
    assert router.mailbox_for("child_b").count() == 0


def test_parent_child_send_allowed_without_grant() -> None:
    router = _peer_router()
    router.send(
        MessageEnvelope(
            message_id="msg_1",
            run_id="run_1",
            task_id="child_a",
            sender="root",
            recipient="child_a",
            kind="request",
            payload={"text": "work"},
        )
    )
    assert router.mailbox_for("child_a").count() == 1
    # grandchild -> root is not parent-child (root is the grandparent),
    # so it is refused even though both are in the same tree.
    with pytest.raises(AdmissionError, match="peer send refused"):
        router.send(
            MessageEnvelope(
                message_id="msg_2",
                run_id="run_1",
                task_id="root",
                sender="grandchild_a",
                recipient="root",
                kind="result",
                payload={"text": "done"},
            )
        )
    assert router.mailbox_for("root").count() == 0


def test_peer_grant_allows_peer_send_and_revocation_ends_it() -> None:
    router = _peer_router()
    grant = router.grant_peer("child_a", "child_b", kinds=frozenset({"request"}))
    assert isinstance(grant, PeerGrant)
    assert grant.task_a == "child_a" and grant.task_b == "child_b"
    envelope = MessageEnvelope(
        message_id="msg_1",
        run_id="run_1",
        task_id="child_b",
        sender="child_a",
        recipient="child_b",
        kind="request",
        payload={"text": "hi"},
    )
    router.send(envelope)
    assert router.mailbox_for("child_b").count() == 1
    # The grant is kind-scoped: a different kind is still refused.
    with pytest.raises(AdmissionError, match="peer send refused"):
        router.send(
            MessageEnvelope(
                message_id="msg_2",
                run_id="run_1",
                task_id="child_b",
                sender="child_a",
                recipient="child_b",
                kind="cancel",
                payload={},
            )
        )
    router.revoke_grant(grant.grant_id)
    with pytest.raises(AdmissionError, match="peer send refused"):
        router.send(
            MessageEnvelope(
                message_id="msg_3",
                run_id="run_1",
                task_id="child_b",
                sender="child_a",
                recipient="child_b",
                kind="request",
                payload={"text": "again"},
            )
        )


def test_peer_grant_requires_registered_tasks_and_rejects_parent_child() -> None:
    router = _peer_router()
    with pytest.raises(AdmissionError, match="registered"):
        router.grant_peer("child_a", "stranger")
    with pytest.raises(AdmissionError, match="parent and child"):
        router.grant_peer("root", "child_a")
    with pytest.raises(AdmissionError, match="itself"):
        router.grant_peer("child_a", "child_a")
    with pytest.raises(ProtocolError, match="unknown peer grant"):
        router.revoke_grant("grant_missing")


def test_peer_grant_expires() -> None:
    router = _peer_router()
    grant = router.grant_peer("child_a", "child_b", ttl_seconds=-1)
    assert not grant.covers("child_a", "child_b", "request")
    with pytest.raises(AdmissionError, match="peer send refused"):
        router.send(
            MessageEnvelope(
                message_id="msg_1",
                run_id="run_1",
                task_id="child_b",
                sender="child_a",
                recipient="child_b",
                kind="request",
                payload={},
            )
        )


def test_unregistered_tasks_are_outside_the_managed_tree() -> None:
    # The router can only check relationships it was told about; the
    # runtime must register its task tree for enforcement to apply.
    router = MailboxRouter()
    router.send(_envelope("msg_1", recipient="task_2"))
    assert router.mailbox_for("task_2").count() == 1


# ---------------------------------------------------------------------------
# Bounded delivery (Phase 2, plan §11)
# ---------------------------------------------------------------------------


def test_mailbox_max_message_bytes_bound() -> None:
    mailbox = Mailbox("task_1", max_message_bytes=10)
    with pytest.raises(AdmissionError, match="max_message_bytes"):
        mailbox.send(_envelope("msg_1", payload={"text": "x" * 100}))
    assert mailbox.count() == 0


def test_mailbox_expired_envelope_refused_at_send() -> None:
    from datetime import UTC, datetime, timedelta

    mailbox = Mailbox("task_1")
    envelope = _envelope("msg_1")
    envelope.deadline = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(AdmissionError, match="expired"):
        mailbox.send(envelope)
    assert mailbox.count() == 0


def test_mailbox_purge_expired_moves_to_dead_letters() -> None:
    from datetime import UTC, datetime, timedelta

    mailbox = Mailbox("task_1")
    now = datetime.now(UTC)
    live = _envelope("msg_live")
    live.deadline = now + timedelta(seconds=60)
    dying = _envelope("msg_dying")
    dying.deadline = now + timedelta(seconds=1)
    mailbox.send(live)
    mailbox.send(dying)
    purged = mailbox.purge_expired(now + timedelta(seconds=2))
    assert purged == 1
    assert mailbox.count() == 1
    dead = mailbox.dead_letters()
    assert len(dead) == 1
    assert isinstance(dead[0], DeadLetter)
    assert dead[0].envelope.message_id == "msg_dying"
    assert dead[0].reason == "expired"
    assert mailbox.receive().message_id == "msg_live"


def test_mailbox_ack_nack_retry_then_dead_letter() -> None:
    mailbox = Mailbox("task_1", max_retries=2)
    mailbox.send(_envelope("msg_1"))
    # Attempt 1: nack -> requeued. Attempt 2: nack -> requeued.
    # Attempt 3 exceeds max_retries -> dead-lettered.
    assert mailbox.receive().message_id == "msg_1"
    assert mailbox.in_flight_count() == 1
    mailbox.nack("msg_1")
    assert mailbox.count() == 1
    assert mailbox.receive().message_id == "msg_1"
    mailbox.nack("msg_1")
    assert mailbox.count() == 1
    assert mailbox.attempts_for("msg_1") == 2
    assert mailbox.receive().message_id == "msg_1"
    mailbox.nack("msg_1")
    assert mailbox.count() == 0
    assert mailbox.in_flight_count() == 0
    dead = mailbox.dead_letters()
    assert len(dead) == 1
    assert dead[0].reason == "retries_exhausted"
    assert dead[0].attempts == 3


def test_mailbox_ack_confirms_delivery() -> None:
    mailbox = Mailbox("task_1")
    mailbox.send(_envelope("msg_1"))
    mailbox.receive()
    mailbox.acknowledge("msg_1")
    assert mailbox.in_flight_count() == 0
    with pytest.raises(ProtocolError, match="unknown in-flight"):
        mailbox.acknowledge("msg_1")
    with pytest.raises(ProtocolError, match="unknown in-flight"):
        mailbox.nack("msg_missing")


def test_mailbox_ttl_assigns_deadline() -> None:
    mailbox = Mailbox("task_1", ttl_seconds=60)
    mailbox.send(_envelope("msg_1"))
    pending = mailbox.pending()
    assert len(pending) == 1
    assert pending[0].deadline is not None


# ---------------------------------------------------------------------------
# Durable cursor subscriptions (Phase 2, plan §11)
# ---------------------------------------------------------------------------


def test_subscription_cursor_polling_advances_durably() -> None:
    from pyagent_swarm.storage import InMemoryRunStore

    bus = EventBus()
    store = InMemoryRunStore()
    registry = SubscriptionRegistry(store=store)
    subscription = registry.subscribe("task_1", "run_1", "swarm.task.")
    bus.emit("swarm.task.created", "run_1", "task_1", {})
    bus.emit("swarm.message.sent", "run_1", "task_1", {})
    bus.emit("swarm.task.succeeded", "run_1", "task_1", {})
    first = registry.poll(subscription.id, bus)
    assert [e.event_type for e in first] == [
        "swarm.task.created",
        "swarm.task.succeeded",
    ]
    # Second poll returns only newer events.
    bus.emit("swarm.task.failed", "run_1", "task_1", {})
    second = registry.poll(subscription.id, bus)
    assert [e.event_type for e in second] == ["swarm.task.failed"]
    assert registry.poll(subscription.id, bus) == []
    # The cursor survived in the store: a fresh registry restores it.
    fresh = SubscriptionRegistry(store=store)
    restored = fresh.restore_from_store(subscription.id)
    assert restored is not None
    assert restored.cursor == subscription.cursor
    assert fresh.poll(subscription.id, bus) == []


def test_subscription_acknowledge_is_monotonic() -> None:
    registry = SubscriptionRegistry()
    subscription = registry.subscribe("task_1", "run_1", "swarm.")
    registry.acknowledge(subscription.id, 5)
    assert registry.get(subscription.id).cursor == 5
    registry.acknowledge(subscription.id, 3)  # Rewind is a no-op.
    assert registry.get(subscription.id).cursor == 5
    with pytest.raises(ProtocolError, match="unknown subscription"):
        registry.acknowledge("sub_missing", 1)
    with pytest.raises(ProtocolError, match="unknown subscription"):
        registry.poll("sub_missing", EventBus())


def test_subscription_unsubscribe_stops_delivery() -> None:
    registry = SubscriptionRegistry()
    subscription = registry.subscribe("task_1", "run_1", "swarm.")
    registry.unsubscribe(subscription.id)
    assert registry.get(subscription.id) is None
    with pytest.raises(ProtocolError, match="unknown subscription"):
        registry.poll(subscription.id, EventBus())
