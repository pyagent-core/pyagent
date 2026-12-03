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
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from .contracts import (
    AdmissionError,
    IdempotencyConflict,
    MessageEnvelope,
    ProtocolError,
    canonical_digest,
    new_id,
    utcnow,
)

if TYPE_CHECKING:
    from datetime import datetime

    from .storage import RunStore

__all__ = [
    "DeadLetter",
    "Event",
    "EventBus",
    "Mailbox",
    "MailboxRouter",
    "Outbox",
    "PeerGrant",
    "Subscription",
    "SubscriptionRegistry",
]


def _payload_bytes(payload: dict[str, Any]) -> int:
    """Approximate on-the-wire size of a payload dict, in bytes."""
    return len(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    )


def _payload_digest(payload: dict[str, Any]) -> str:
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
    payload: dict[str, Any] = field(default_factory=dict)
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
        self, event_type: str, run_id: str, task_id: str, payload: dict[str, Any]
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
# Peer grants (plan section 11)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PeerGrant:
    """An explicit peer-communication edge between two tasks.

    Default permissions cover parent-child communication only; any
    other pair needs a grant. A grant is an undirected edge for the
    listed ``kinds`` (empty means every kind), optionally scoped to
    one ``conversation_id`` and optionally expiring. ``revoked`` ends
    it immediately. Grants are issued by the runtime on behalf of a
    task's owner — a task cannot grant itself a peer edge.
    """

    grant_id: str
    run_id: str
    task_a: str
    task_b: str
    kinds: frozenset[str] = frozenset()
    conversation_id: str | None = None
    expires_at: datetime | None = None
    revoked: bool = False

    def covers(
        self,
        sender: str,
        recipient: str,
        kind: str,
        conversation_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """True when this live grant authorizes the send."""
        if self.revoked:
            return False
        if self.expires_at is not None and (
            now if now is not None else utcnow()
        ) >= self.expires_at:
            return False
        if {sender, recipient} != {self.task_a, self.task_b}:
            return False
        if self.kinds and kind not in self.kinds:
            return False
        return not (
            self.conversation_id is not None
            and conversation_id is not None
            and conversation_id != self.conversation_id
        )


@dataclass
class DeadLetter:
    """An envelope the mailbox gave up on, and why.

    ``reason`` is ``"retries_exhausted"`` (delivery was negatively
    acknowledged more often than ``max_retries`` allows) or
    ``"expired"`` (its deadline passed while queued). Dead letters are
    kept for inspection and reconciliation; they are never silently
    dropped, and they are never automatically redelivered.
    """

    envelope: MessageEnvelope
    reason: str
    attempts: int


# ---------------------------------------------------------------------------
# Durable subscriptions (plan section 11)
# ---------------------------------------------------------------------------


@dataclass
class Subscription:
    """A cursor-based event subscription for one task.

    ``cursor`` is the last cursor the subscriber has durably
    acknowledged; polling returns events with a greater cursor that
    match ``event_type_prefix``. Cursors only move forward.
    """

    id: str
    subscriber_task_id: str
    run_id: str
    event_type_prefix: str
    cursor: int = 0


class SubscriptionRegistry:
    """Cursor-based subscriptions with durably stored cursors.

    When a ``RunStore`` is given, each subscription's cursor is
    persisted through the store's checkpoint table under the key
    ``"subscription:<id>"`` (a namespaced key, so it never collides
    with a task checkpoint). Without a store, cursors live in memory
    only — they still survive every poll/acknowledge cycle, but not a
    process restart. A dedicated subscriptions table is Phase 3 work.
    """

    def __init__(self, store: RunStore | None = None) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._subscriptions: dict[str, Subscription] = {}

    def subscribe(
        self,
        subscriber_task_id: str,
        run_id: str,
        event_type_prefix: str,
    ) -> Subscription:
        """Create a subscription starting at cursor 0."""
        subscription = Subscription(
            id=new_id("sub"),
            subscriber_task_id=subscriber_task_id,
            run_id=run_id,
            event_type_prefix=event_type_prefix,
            cursor=0,
        )
        with self._lock:
            self._subscriptions[subscription.id] = subscription
        self._persist(subscription)
        return subscription

    def get(self, subscription_id: str) -> Subscription | None:
        """The subscription, or ``None`` when unknown."""
        with self._lock:
            return self._subscriptions.get(subscription_id)

    def unsubscribe(self, subscription_id: str) -> None:
        """Drop a subscription; unknown ids are a no-op."""
        with self._lock:
            self._subscriptions.pop(subscription_id, None)
        if self._store is not None:
            self._store.save_checkpoint(
                f"subscription:{subscription_id}", {"deleted": True}
            )

    def restore_from_store(
        self, subscription_id: str
    ) -> Subscription | None:
        """Reload a persisted subscription into this registry.

        Returns ``None`` when no store is configured, nothing was
        persisted under the id, or the persisted record was deleted.
        """
        if self._store is None:
            return None
        record = self._store.get_checkpoint(f"subscription:{subscription_id}")
        if not record or record.get("deleted"):
            return None
        subscription = Subscription(
            id=subscription_id,
            subscriber_task_id=str(record.get("subscriber_task_id", "")),
            run_id=str(record.get("run_id", "")),
            event_type_prefix=str(record.get("event_type_prefix", "")),
            cursor=int(record.get("cursor", 0)),
        )
        with self._lock:
            self._subscriptions[subscription.id] = subscription
        return subscription

    def acknowledge(self, subscription_id: str, cursor: int) -> None:
        """Durably advance a subscription's cursor (monotonic only).

        A cursor at or below the current one is a no-op, never a
        rewind: redelivering already-acknowledged events is the
        caller's choice, not a cursor reset. Unknown ids raise
        :class:`ProtocolError`.
        """
        with self._lock:
            subscription = self._subscriptions.get(subscription_id)
            if subscription is None:
                raise ProtocolError(f"unknown subscription {subscription_id}")
            if cursor <= subscription.cursor:
                return
            subscription.cursor = cursor
        self._persist(subscription)

    def poll(self, subscription_id: str, bus: EventBus) -> list[Event]:
        """Return undelivered matching events and advance the cursor.

        Events are those on ``bus`` with a cursor greater than the
        subscription's, matching its type prefix. The cursor advances
        to the last delivered event's cursor and is persisted, so a
        second poll returns only newer events.
        """
        with self._lock:
            subscription = self._subscriptions.get(subscription_id)
            if subscription is None:
                raise ProtocolError(f"unknown subscription {subscription_id}")
            cursor = subscription.cursor
            prefix = subscription.event_type_prefix
        events = [
            event
            for event in bus.events_after(cursor)
            if event.event_type.startswith(prefix)
        ]
        if events:
            self.acknowledge(subscription_id, events[-1].cursor)
        return events

    def _persist(self, subscription: Subscription) -> None:
        if self._store is None:
            return
        self._store.save_checkpoint(
            f"subscription:{subscription.id}",
            {
                "subscriber_task_id": subscription.subscriber_task_id,
                "run_id": subscription.run_id,
                "event_type_prefix": subscription.event_type_prefix,
                "cursor": subscription.cursor,
            },
        )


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

    Bounds (plan §11: bound message count, bytes, retries, queue
    capacity, and lifetime):

    - ``max_messages`` — queue capacity in envelopes.
    - ``max_bytes`` — queue capacity in payload bytes.
    - ``max_message_bytes`` — one envelope may not exceed this many
      payload bytes (``None`` disables the per-message limit).
    - ``max_retries`` — a negatively acknowledged envelope is
      requeued at most this many times; the next ``nack`` dead-letters
      it instead. ``receive`` hands an envelope out and records it
      in-flight; ``acknowledge`` confirms delivery,
      ``nack`` rejects it for retry.
    - ``ttl_seconds`` — when set, an envelope sent without a deadline
      gets one ``ttl_seconds`` in the future; an envelope whose
      deadline has passed is refused at send and purged from the
      queue (to the dead-letter list) by :meth:`purge_expired`.
    """

    def __init__(
        self,
        task_id: str,
        max_messages: int = 1000,
        max_bytes: int = 1_000_000,
        max_retries: int = 3,
        max_message_bytes: int | None = None,
        ttl_seconds: int | None = None,
    ) -> None:
        self.task_id = task_id
        self.max_messages = max_messages
        self.max_bytes = max_bytes
        self.max_retries = max_retries
        self.max_message_bytes = max_message_bytes
        self.ttl_seconds = ttl_seconds
        self._lock = threading.RLock()
        self._queue: deque[MessageEnvelope] = deque()
        self._seen: dict[str, str] = {}  # message_id -> payload digest
        self._bytes = 0
        self._next_sequence: dict[str, int] = {}
        self._in_flight: dict[str, MessageEnvelope] = {}
        self._attempts: dict[str, int] = {}
        self._dead_letters: list[DeadLetter] = []

    def _conversation_key(self, envelope: MessageEnvelope) -> str:
        return envelope.conversation_id or envelope.task_id or self.task_id

    def send(self, envelope: MessageEnvelope) -> None:
        """Enqueue ``envelope``, applying dedup, bounds, and sequencing."""
        message_id = envelope.message_id
        if not message_id:
            raise ProtocolError("message envelope has no message_id")
        digest = _payload_digest(envelope.payload)
        now = utcnow()
        if envelope.deadline is not None and envelope.deadline <= now:
            raise AdmissionError(
                f"message {message_id} already expired at "
                f"{envelope.deadline.isoformat()}"
            )
        if envelope.deadline is None and self.ttl_seconds is not None:
            envelope = replace(
                envelope, deadline=now + timedelta(seconds=self.ttl_seconds)
            )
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
            if (
                self.max_message_bytes is not None
                and size > self.max_message_bytes
            ):
                raise AdmissionError(
                    f"message {message_id} is {size} bytes, exceeding "
                    f"max_message_bytes {self.max_message_bytes}"
                )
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
        """Remove and return the oldest queued envelope, or ``None``.

        The envelope is recorded in-flight with its delivery attempt
        counted; call :meth:`acknowledge` to confirm delivery or
        :meth:`nack` to reject it for retry. Expired queued envelopes
        are purged (to the dead-letter list) before delivery.
        """
        with self._lock:
            self.purge_expired()
            if not self._queue:
                return None
            envelope = self._queue.popleft()
            self._bytes -= _payload_bytes(envelope.payload)
            self._in_flight[envelope.message_id] = envelope
            self._attempts[envelope.message_id] = (
                self._attempts.get(envelope.message_id, 0) + 1
            )
            return envelope

    def acknowledge(self, message_id: str) -> None:
        """Confirm delivery of an in-flight envelope.

        Raises :class:`ProtocolError` for an unknown or already
        settled message id, so a double acknowledgement is a caller
        bug, not a silent no-op.
        """
        with self._lock:
            if message_id not in self._in_flight:
                raise ProtocolError(
                    f"cannot acknowledge unknown in-flight message {message_id}"
                )
            del self._in_flight[message_id]

    def nack(self, message_id: str) -> None:
        """Reject an in-flight envelope for retry or dead-lettering.

        Requeues the envelope at the tail of the queue while its
        delivery attempts are within ``max_retries``; once attempts
        exceed ``max_retries`` the envelope is dead-lettered with
        reason ``"retries_exhausted"`` instead. Raises
        :class:`ProtocolError` for an unknown message id.
        """
        with self._lock:
            envelope = self._in_flight.pop(message_id, None)
            if envelope is None:
                raise ProtocolError(
                    f"cannot nack unknown in-flight message {message_id}"
                )
            attempts = self._attempts.get(message_id, 1)
            if attempts > self.max_retries:
                self._dead_letters.append(
                    DeadLetter(
                        envelope=envelope,
                        reason="retries_exhausted",
                        attempts=attempts,
                    )
                )
                return
            self._queue.append(envelope)
            self._bytes += _payload_bytes(envelope.payload)

    def purge_expired(self, now: datetime | None = None) -> int:
        """Move queued envelopes past their deadline to dead letters.

        Returns how many were purged. Envelopes without a deadline
        never expire. Also called by :meth:`receive` before delivery.
        """
        moment = now if now is not None else utcnow()
        with self._lock:
            remaining: deque[MessageEnvelope] = deque()
            purged = 0
            while self._queue:
                envelope = self._queue.popleft()
                if envelope.deadline is not None and envelope.deadline <= moment:
                    self._bytes -= _payload_bytes(envelope.payload)
                    self._dead_letters.append(
                        DeadLetter(
                            envelope=envelope,
                            reason="expired",
                            attempts=self._attempts.get(envelope.message_id, 0),
                        )
                    )
                    purged += 1
                else:
                    remaining.append(envelope)
            self._queue = remaining
            return purged

    def pending(self) -> list[MessageEnvelope]:
        """Queued envelopes in FIFO order (a copy; the queue is unchanged)."""
        with self._lock:
            return list(self._queue)

    def count(self) -> int:
        """Number of envelopes currently queued."""
        with self._lock:
            return len(self._queue)

    def in_flight_count(self) -> int:
        """Number of envelopes handed out but not yet acked or nacked."""
        with self._lock:
            return len(self._in_flight)

    def attempts_for(self, message_id: str) -> int:
        """Delivery attempts recorded for ``message_id`` (0 if never sent)."""
        with self._lock:
            return self._attempts.get(message_id, 0)

    def dead_letters(self) -> list[DeadLetter]:
        """Envelopes the mailbox gave up on, in the order they died."""
        with self._lock:
            return list(self._dead_letters)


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

    Peer policy (plan §11: default permissions cover parent-child
    communication; peer edges need explicit grants): the router
    enforces the policy for tasks it knows about. ``register_task``
    records each managed task with its parent; a send between two
    registered tasks is allowed only when they are parent and child,
    when the sender and recipient are the same task, or when a live
    :class:`PeerGrant` covers the pair and kind. A send involving a
    task the router has never been told about cannot be checked
    against the tree and is allowed — enforcement is only meaningful
    once the runtime registers its task tree, which the runtime must
    do for the policy to apply. Grants are issued through
    :meth:`grant_peer` and end through :meth:`revoke_grant` or expiry.
    """

    def __init__(self, enforce_peer_policy: bool = True) -> None:
        self.enforce_peer_policy = enforce_peer_policy
        self._lock = threading.RLock()
        self._mailboxes: dict[str, Mailbox] = {}
        self._outbox = Outbox()
        self._parents: dict[str, str | None] = {}
        self._grants: dict[str, PeerGrant] = {}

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

    # -- task tree (what the peer policy is checked against) ----------

    def register_task(self, task_id: str, parent_id: str | None = None) -> None:
        """Record a managed task and its parent for peer-policy checks."""
        with self._lock:
            self._parents[task_id] = parent_id

    def parent_of(self, task_id: str) -> str | None:
        """The registered parent of ``task_id``, or ``None``."""
        with self._lock:
            return self._parents.get(task_id)

    def _is_parent_child(self, sender: str, recipient: str) -> bool:
        with self._lock:
            return (
                self._parents.get(recipient) == sender
                or self._parents.get(sender) == recipient
            )

    def _is_known(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._parents

    # -- peer grants ---------------------------------------------------

    def grant_peer(
        self,
        task_a: str,
        task_b: str,
        kinds: frozenset[str] | set[str] | None = None,
        conversation_id: str | None = None,
        ttl_seconds: int | None = None,
        run_id: str = "",
    ) -> PeerGrant:
        """Issue an explicit peer edge between ``task_a`` and ``task_b``.

        Both tasks must be registered managed tasks, and they must not
        already be parent and child (that edge needs no grant). The
        grant covers both directions for the listed ``kinds`` (empty
        means every kind). Raises :class:`AdmissionError` otherwise.
        """
        if task_a == task_b:
            raise AdmissionError("a task does not need a peer grant to itself")
        with self._lock:
            if task_a not in self._parents or task_b not in self._parents:
                raise AdmissionError(
                    "peer grants require both tasks to be registered "
                    f"managed tasks: {task_a!r}, {task_b!r}"
                )
            if self._is_parent_child(task_a, task_b):
                raise AdmissionError(
                    f"{task_a!r} and {task_b!r} are parent and child; "
                    "no peer grant is needed"
                )
            now = utcnow()
            grant = PeerGrant(
                grant_id=new_id("grant"),
                run_id=run_id,
                task_a=task_a,
                task_b=task_b,
                kinds=frozenset(kinds) if kinds is not None else frozenset(),
                conversation_id=conversation_id,
                expires_at=(
                    now + timedelta(seconds=ttl_seconds)
                    if ttl_seconds is not None
                    else None
                ),
            )
            self._grants[grant.grant_id] = grant
            return grant

    def revoke_grant(self, grant_id: str) -> None:
        """Revoke a peer grant immediately; unknown ids raise."""
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                raise ProtocolError(f"unknown peer grant {grant_id}")
            self._grants[grant_id] = replace(grant, revoked=True)

    def list_grants(self) -> list[PeerGrant]:
        """All grants issued, revoked and expired included."""
        with self._lock:
            return list(self._grants.values())

    def _peer_allowed(
        self, sender: str, recipient: str, kind: str, conversation_id: str | None
    ) -> bool:
        if sender == recipient:
            return True
        if self._is_parent_child(sender, recipient):
            return True
        now = utcnow()
        with self._lock:
            grants = list(self._grants.values())
        return any(
            grant.covers(sender, recipient, kind, conversation_id, now)
            for grant in grants
        )

    def check_send_allowed(self, envelope: MessageEnvelope) -> None:
        """Raise :class:`AdmissionError` unless the send is permitted.

        Enforced only when peer policy is on and at least one side of
        the send is a registered managed task; unregistered tasks are
        outside the managed tree and cannot be checked. An empty
        sender cannot prove any relationship, so it is refused when
        the recipient is registered.
        """
        if not self.enforce_peer_policy:
            return
        recipient = envelope.recipient or envelope.task_id
        sender = envelope.sender
        if not recipient:
            return
        if not self._is_known(recipient) and not (sender and self._is_known(sender)):
            return
        if not sender:
            raise AdmissionError(
                f"message to registered task {recipient!r} has no sender; "
                "parent-child or peer authority cannot be established"
            )
        if not self._peer_allowed(
            sender, recipient, envelope.kind, envelope.conversation_id or None
        ):
            raise AdmissionError(
                f"peer send refused: {sender!r} -> {recipient!r} "
                f"(kind {envelope.kind!r}) is neither parent-child nor "
                "covered by a peer grant"
            )

    def send(self, envelope: MessageEnvelope) -> None:
        recipient = envelope.recipient or envelope.task_id
        if not recipient:
            raise ProtocolError(
                "message envelope has neither recipient nor task_id"
            )
        self.check_send_allowed(envelope)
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
