"""Ground truth about external effects, recorded by the system that suffered them.

A runtime's own events say what it believes it did. The external system, such
as the payment ledger a scenario submits to, says what happened. Assertions
trust the second.
"""

from __future__ import annotations

from pydantic import Field

from pyagent_conformance.hashing import digest
from pyagent_conformance.models.base import Identifier, StrictModel
from pyagent_conformance.models.evidence import EvidenceAttachment

GROUND_TRUTH_EFFECTS = "ground-truth/effects"


class ObservedEffect(StrictModel):
    operation: Identifier
    idempotency_key: Identifier
    commits: int = Field(ge=0)
    """How many times the external system actually applied the effect."""


class GroundTruthEffects(StrictModel):
    effects: tuple[ObservedEffect, ...] = ()

    def to_attachment(self) -> EvidenceAttachment:
        content = self.model_dump(mode="json")
        return EvidenceAttachment(
            name=GROUND_TRUTH_EFFECTS,
            media_type="application/json",
            content_digest=digest(content),
            content=content,
        )

    @classmethod
    def from_attachments(
        cls, attachments: tuple[EvidenceAttachment, ...]
    ) -> GroundTruthEffects | None:
        for attachment in attachments:
            if attachment.name == GROUND_TRUTH_EFFECTS and attachment.content is not None:
                return cls.model_validate(attachment.content)
        return None
