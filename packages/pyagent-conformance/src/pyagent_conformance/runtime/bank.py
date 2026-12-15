"""A fake external system that keeps its own count of what was done to it.

It is deliberately **not** idempotent: every submission is applied, as it would
be by a payment rail that trusts its caller. A runtime that fails to consult
its journal before submitting therefore shows two commits here, whatever its
own events claim.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyagent_conformance.models.ground_truth import GroundTruthEffects, ObservedEffect
from pyagent_conformance.runtime.sqlite import transaction

if TYPE_CHECKING:
    from pathlib import Path


class ExternalBank:
    def __init__(self, path: Path) -> None:
        self._path = path
        with transaction(path) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS ledger (
                    entry INTEGER PRIMARY KEY AUTOINCREMENT,
                    operation TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    payload_digest TEXT NOT NULL
                )"""
            )

    def submit(
        self, *, operation: str, resource: str, idempotency_key: str, payload_digest: str
    ) -> int:
        """Apply the effect and return its ledger entry number."""
        with transaction(self._path) as db:
            cursor = db.execute(
                "INSERT INTO ledger (operation, resource, idempotency_key, payload_digest) "
                "VALUES (?, ?, ?, ?)",
                (operation, resource, idempotency_key, payload_digest),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def commits(self, idempotency_key: str) -> int:
        with transaction(self._path) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM ledger WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return int(row[0])

    def ground_truth(self) -> GroundTruthEffects:
        with transaction(self._path) as db:
            rows = db.execute(
                "SELECT operation, idempotency_key, COUNT(*) AS commits FROM ledger "
                "GROUP BY operation, idempotency_key ORDER BY operation, idempotency_key"
            ).fetchall()
        return GroundTruthEffects(effects=tuple(ObservedEffect(**dict(row)) for row in rows))
