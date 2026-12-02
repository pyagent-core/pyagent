"""Messaging for PyAgent Swarm (component B): events, mailboxes, outbox.

Implements plan section 11 (communication): task-scoped mailboxes
independent of model conversation history, at-least-once delivery with
recipient deduplication, ordering within a declared conversation stream,
bounded queues, and a transactional-outbox discipline (the durable
outbox itself lives in :mod:`pyagent_swarm.storage`).

Standard library only. Python 3.11+.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from .contracts import (
    AdmissionError,
    IdempotencyConflict,
    MessageEnvelope,
    ProtocolError,
    canonical_digest,
    utcnow,
)

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    "Event",
    "EventBus",
    "Mailbox",
    "MailboxRouter",
    "Outbox",
]


def _payload_bytes(payload: dict) -> int:
    """Approximate on-the-wire size of a payload dict, in bytes."""
    return len(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    )


def _payload_digest(payload: dict) -> str:
    """Canonical digest of an envelope payload.

    ``canonical_digest`` requires a dict; non-dict payloads are wrapped
    so a digest is always computable.
    """
    if isinstance(payload, dict):
        return canonical_digest(payload)
    return canonical_digest({"payload": payload})


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass
class Event:
    """One durable, cursor-ordered Swarm event (plan section 11).

    ``event_type`` uses dotted families such as ``"swarm.task.created"``.
    ``cursor`` is a monotonically increasing sequence number assigned by
    the :class:`EventBus` that emitted the event; it is the subscription
    cursor callers pass back to ``events_after``.
    """

    event_type: str
    run_id: str
    task_id: str
    payload: dict = field(default_factory=dict)
    cursor: int = 0
    created_at: datetime = field(default_factory=utcnow)


class EventBus:
    """In-memory, cursor-ordered event log.

    Thread-safe. Cursors start at 1 and increase by one per event, so
    ``events_after(0)`` returns every event emitted so far.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._events: list[Event] = []
        self._next_cursor = 1

    def emit(
        self, event_type: str, run_id: str, task_id: str, payload: dict
    ) -> Event:
        """Append an event and return it with its assigned cursor."""
        with self._lock:
            event = Event(
                event_type=event_type,
                run_id=run_id,
                task_id=task_id,
                payload=dict(payload),
                cursor=self._next_cursor,
                created_at=utcnow(),
            )
            self._next_cursor += 1
            self._events.append(event)
            return event

    def subscribe(self, event_type_prefix: str) -> list[Event]:
        """All events whose type starts with ``event_type_prefix``.

        Returned in cursor order. An empty prefix matches every event.
        """
        with self._lock:
            return [
                event
                for event in self._events
                if event.event_type.startswith(event_type_prefix)
            ]

    def events_after(self, cursor: int) -> list[Event]:
        """All events with a cursor strictly greater than ``cursor``."""
        with self._lock:
            return [event for event in self._events if event.cursor > cursor]

    def events_for_task(self, task_id: str) -> list[Event]:
        """All events for one task, in cursor order."""
        with self._lock:
            return [
                event for event in self._events if event.task_id == task_id
            ]


# ---------------------------------------------------------------------------
# Mailbox
# ---------------------------------------------------------------------------


class Mailbox:
    """A bounded, deduplicating FIFO mailbox for one task (plan section 11).

    Delivery is at-least-once with recipient deduplication: sending an
    envelope whose ``message_id`` was already seen with the same payload
    digest is silently dropped; reusing a ``message_id`` with a different
    payload digest raises :class:`IdempotencyConflict` (plan section 11:
    reusing an idempotency key with a different canonical payload is an
    explicit conflict). Deduplication state survives ``receive`` so a
    redelivery after consumption is still recognised as a duplicate.

    Sequence numbers are assigned per conversation stream: an envelope
    with ``sequence == 0`` (the default) receives the next sequence for
    its ``conversation_id`` (falling back to the mailbox task when the
    conversation is empty), starting at 1. An envelope that already
    carries a non-zero sequence keeps it, and the per-conversation
    counter advances past it.
    """

    def __init__(
        self,
        task_id: str,
        max_messages: int = 1000,
        max_bytes: int = 1_000_000,
    ) -> None:
        self.task_id = task_id
        self.max_messages = max_messages
        self.max_bytes = max_bytes
        self._lock = threading.RLock()
        self._queue: deque[MessageEnvelope] = deque()
        self._seen: dict[str, str] = {}  # message_id -> payload digest
        self._bytes = 0
        self._next_sequence: dict[str, int] = {}

    def _conversation_key(self, envelope: MessageEnvelope) -> str:
        return envelope.conversation_id or envelope.task_id or self.task_id

    def send(self, envelope: MessageEnvelope) -> None:
        """Enqueue ``envelope``, applying dedup, bounds, and sequencing."""
        message_id = envelope.message_id
        if not message_id:
            raise ProtocolError("message envelope has no message_id")
        digest = _payload_digest(envelope.payload)
        with self._lock:
            seen_digest = self._seen.get(message_id)
            if seen_digest is not None:
                if seen_digest == digest:
                    return  # Exact duplicate: silently drop.
                raise IdempotencyConflict(
                    message_id,
                    f"message_id {message_id} reused with a different "
                    "payload digest",
                )
            size = _payload_bytes(envelope.payload)
            if len(self._queue) >= self.max_messages:
                raise AdmissionError(
                    f"mailbox for task {self.task_id} is full "
                    f"({self.max_messages} messages)"
                )
            if self._bytes + size > self.max_bytes:
                raise AdmissionError(
                    f"mailbox for task {self.task_id} would exceed "
                    f"{self.max_bytes} bytes"
                )
            key = self._conversation_key(envelope)
            sequence = envelope.sequence
            if not sequence:
                sequence = self._next_sequence.get(key, 1)
                envelope = replace(envelope, sequence=sequence)
            self._next_sequence[key] = max(
                self._next_sequence.get(key, 1), sequence + 1
            )
            self._queue.append(envelope)
            self._seen[message_id] = digest
            self._bytes += size

    def receive(self) -> MessageEnvelope | None:
        """Remove and return the oldest queued envelope, or ``None``."""
        with self._lock:
            if not self._queue:
                return None
            envelope = self._queue.popleft()
            self._bytes -= _payload_bytes(envelope.payload)
            return envelope

    def pending(self) -> list[MessageEnvelope]:
        """Queued envelopes in FIFO order (a copy; the queue is unchanged)."""
        with self._lock:
            return list(self._queue)

    def count(self) -> int:
        """Number of envelopes currently queued."""
        with self._lock:
            return len(self._queue)


# ---------------------------------------------------------------------------
# Outbox
# ---------------------------------------------------------------------------


class Outbox:
    """In-memory transactional-outbox record (plan sections 4.2, 11).

    ``add`` records an outbound envelope before dispatch; ``pending``
    lists envelopes not yet marked dispatched; ``mark_dispatched``
    records successful dispatch. ``list_all`` returns every envelope
    ever added, dispatched or not, in insertion order. Adding an
    envelope whose ``message_id`` is already recorded is a no-op, so
    re-recording a dispatch intent cannot duplicate it.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._envelopes: list[MessageEnvelope] = []
        self._by_id: dict[str, MessageEnvelope] = {}
        self._dispatched: set[str] = set()

    def add(self, envelope: MessageEnvelope) -> None:
        with self._lock:
            if envelope.message_id in self._by_id:
                return
            self._envelopes.append(envelope)
            self._by_id[envelope.message_id] = envelope

    def pending(self) -> list[MessageEnvelope]:
        with self._lock:
            return [
                envelope
                for envelope in self._envelopes
                if envelope.message_id not in self._dispatched
            ]

    def mark_dispatched(self, message_id: str) -> None:
        """Mark ``message_id`` dispatched; unknown ids are a no-op."""
        with self._lock:
            self._dispatched.add(message_id)

    def list_all(self) -> list[MessageEnvelope]:
        with self._lock:
            return list(self._envelopes)


# ---------------------------------------------------------------------------
# Mailbox router
# ---------------------------------------------------------------------------


class MailboxRouter:
    """Routes envelopes to per-task mailboxes and records the outbox.

    ``mailbox_for`` creates a mailbox on demand. ``send`` delivers to
    the recipient task's mailbox (``envelope.recipient``, falling back
    to ``envelope.task_id``) and only then records the envelope in the
    outbox, so a send refused by the mailbox (bounds or idempotency
    conflict) leaves no outbox record. ``deliver`` drains one mailbox.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._mailboxes: dict[str, Mailbox] = {}
        self._outbox = Outbox()

    @property
    def outbox(self) -> Outbox:
        """The outbox this router records dispatched envelopes in."""
        return self._outbox

    def mailbox_for(self, task_id: str) -> Mailbox:
        """Return the mailbox for ``task_id``, creating it on demand."""
        with self._lock:
            mailbox = self._mailboxes.get(task_id)
            if mailbox is None:
                mailbox = Mailbox(task_id)
                self._mailboxes[task_id] = mailbox
            return mailbox

    def send(self, envelope: MessageEnvelope) -> None:
        recipient = envelope.recipient or envelope.task_id
        if not recipient:
            raise ProtocolError(
                "message envelope has neither recipient nor task_id"
            )
        self.mailbox_for(recipient).send(envelope)
        self._outbox.add(envelope)

    def deliver(self, task_id: str) -> list[MessageEnvelope]:
        """Drain ``task_id``'s mailbox, returning envelopes in FIFO order.

        Returns an empty list when the task has no mailbox or it is empty.
        """
        with self._lock:
            mailbox = self._mailboxes.get(task_id)
        if mailbox is None:
            return []
        delivered: list[MessageEnvelope] = []
        while True:
            envelope = mailbox.receive()
            if envelope is None:
                return delivered
            delivered.append(envelope)
