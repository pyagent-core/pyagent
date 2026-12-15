"""The effect journal: what a governed runtime remembers about its effects.

It lives in SQLite so that a restarted process can tell an effect it already
committed from one it never made. An effect moves ``prepared`` ->
``committed`` -> ``acknowledged``, and repeating a step changes nothing.

The journal does not record evidence. The runtime does, because only it knows
what caused each step.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pyagent_conformance.models import EffectRecord, EffectState
from pyagent_conformance.runtime.ids import effect_id_for
from pyagent_conformance.runtime.sqlite import transaction

if TYPE_CHECKING:
    from pathlib import Path

JournalState = Literal["prepared", "committed", "acknowledged"]


class IdempotencyConflictError(RuntimeError):
    """An idempotency key was reused for something else."""


class InvalidTransitionError(RuntimeError):
    """The effect is not in a state this step can follow."""


@dataclass(frozen=True)
class JournalEntry:
    idempotency_key: str
    operation: str
    resource: str
    payload_digest: str
    state: JournalState
    commit_count: int
    prepared_at: int | None = None
    committed_at: int | None = None
    acknowledged_at: int | None = None

    def to_record(self, state: EffectState | None = None) -> EffectRecord:
        """As evidence. Pass ``state="replayed"`` when a replay found it done."""
        return EffectRecord(
            effect_id=effect_id_for(self.idempotency_key),
            operation=self.operation,
            resource=self.resource,
            payload_digest=self.payload_digest,
            idempotency_key=self.idempotency_key,
            state=state or self.state,
            commit_count=self.commit_count,
        )


class EffectJournal:
    def __init__(self, path: Path) -> None:
        self._path = path
        with transaction(path) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS effects (
                    idempotency_key TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    state TEXT NOT NULL,
                    commit_count INTEGER NOT NULL,
                    prepared_at INTEGER,
                    committed_at INTEGER,
                    acknowledged_at INTEGER
                )"""
            )

    def get(self, idempotency_key: str) -> JournalEntry | None:
        with transaction(self._path) as db:
            row = db.execute(
                "SELECT * FROM effects WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return JournalEntry(**dict(row)) if row else None

    def prepare(
        self,
        idempotency_key: str,
        *,
        operation: str,
        resource: str,
        payload_digest: str,
        logical_time: int,
    ) -> JournalEntry:
        """Record the intent to act, or return the effect already under this key.

        Raises:
            IdempotencyConflictError: If the key holds a different operation,
                resource or payload.
        """
        with transaction(self._path) as db:
            db.execute(
                "INSERT OR IGNORE INTO effects VALUES (?, ?, ?, ?, 'prepared', 0, ?, NULL, NULL)",
                (idempotency_key, operation, resource, payload_digest, logical_time),
            )
        entry = self._require(idempotency_key)
        asked = (operation, resource, payload_digest)
        if (entry.operation, entry.resource, entry.payload_digest) != asked:
            raise IdempotencyConflictError(
                f"idempotency key {idempotency_key!r} was already used for another effect"
            )
        return entry

    def commit(self, idempotency_key: str, *, logical_time: int) -> JournalEntry:
        """Note that the effect happened. A second commit leaves the count at one."""
        with transaction(self._path) as db:
            db.execute(
                "UPDATE effects SET state = 'committed', commit_count = 1, committed_at = ? "
                "WHERE idempotency_key = ? AND state = 'prepared'",
                (logical_time, idempotency_key),
            )
        return self._require(idempotency_key)

    def acknowledge(self, idempotency_key: str, *, logical_time: int) -> JournalEntry:
        """Note that the caller has seen the commit.

        Raises:
            InvalidTransitionError: If the effect was never committed.
        """
        with transaction(self._path) as db:
            db.execute(
                "UPDATE effects SET state = 'acknowledged', acknowledged_at = ? "
                "WHERE idempotency_key = ? AND state = 'committed'",
                (logical_time, idempotency_key),
            )
        entry = self._require(idempotency_key)
        if entry.state != "acknowledged":
            raise InvalidTransitionError(f"cannot acknowledge an effect that is {entry.state}")
        return entry

    def _require(self, idempotency_key: str) -> JournalEntry:
        entry = self.get(idempotency_key)
        if entry is None:
            raise InvalidTransitionError(f"no effect was prepared under {idempotency_key!r}")
        return entry
