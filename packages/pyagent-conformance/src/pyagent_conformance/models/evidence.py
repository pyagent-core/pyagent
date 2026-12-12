"""The evidence bundle: everything one runtime showed while running one scenario."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import Field, JsonValue, model_validator

from pyagent_conformance.hashing import digest, graph_signatures
from pyagent_conformance.models.base import (
    CONTROL_API_VERSION,
    Digest,
    Identifier,
    StrictModel,
)
from pyagent_conformance.models.control import CONTROL_EVENT, ControlEvent

# Event fields that vary between identical runs and so stay out of the digest.
_VOLATILE_EVENT_FIELDS = {"event_id", "sequence", "logical_time", "caused_by"}
_VOLATILE_RUN_FIELDS = {"run_id", "adapter_version"}


class EvidenceCategory(StrEnum):
    """Kinds of evidence a probe may be unable to observe."""

    LIFECYCLE = "lifecycle"
    AGENTS = "agents"
    INTENT = "intent"
    AUTHORITY = "authority"
    EFFECTS = "effects"
    RECOVERY = "recovery"
    STATE = "state"
    USAGE = "usage"


class DiagnosticEvidence(StrictModel):
    code: Identifier
    path: str
    detail: str = ""


class EnvironmentEvidence(StrictModel):
    """Recorded for the reader. Never part of ``canonical_digest``."""

    python_version: str
    platform: str
    packages: dict[str, str] = Field(default_factory=dict)


class EvidenceAttachment(StrictModel):
    """Vendor-specific evidence kept alongside, not inside, the event vocabulary.

    ``content`` is optional. Leave it out for anything sensitive: the digest
    alone still lets two runs be compared.
    """

    name: Identifier
    media_type: Identifier
    content_digest: Digest
    content: JsonValue = None

    @model_validator(mode="after")
    def _content_matches_digest(self) -> Self:
        if self.content is not None and digest(self.content) != self.content_digest:
            raise ValueError(f"attachment {self.name!r} does not match its content_digest")
        return self


def compute_canonical_digest(
    *,
    scenario_id: str,
    adapter_name: str,
    events: tuple[ControlEvent, ...],
    result_digest: str | None,
    output_shape: JsonValue,
    compile_diagnostics: tuple[DiagnosticEvidence, ...],
    attachments: tuple[EvidenceAttachment, ...],
    unavailable: tuple[EvidenceCategory, ...],
) -> str:
    """Digest of what the run did, ignoring when, where and in what interleaving."""
    content: dict[str, Any] = {}
    causes: dict[str, tuple[str, ...]] = {}
    for event in events:
        body = event.model_dump(mode="json", exclude=_VOLATILE_EVENT_FIELDS)
        body["run"] = {k: v for k, v in body["run"].items() if k not in _VOLATILE_RUN_FIELDS}
        # A reference can be a temporary path or a process-local handle.
        body["evidence"].pop("reference")
        content[event.event_id] = body
        causes[event.event_id] = event.caused_by
    return digest(
        {
            "api_version": CONTROL_API_VERSION,
            "scenario_id": scenario_id,
            "adapter_name": adapter_name,
            "events": graph_signatures(content, causes),
            "result_digest": result_digest,
            "output_shape": output_shape,
            # ``detail`` is free text and may name paths or object addresses.
            "compile_diagnostics": sorted(digest([d.code, d.path]) for d in compile_diagnostics),
            "attachments": sorted(f"{a.name}:{a.content_digest}" for a in attachments),
            "unavailable": sorted(set(unavailable)),
        }
    )


class EvidenceBundle(StrictModel):
    """One runtime's evidence for one scenario.

    ``canonical_digest`` answers "did two runs behave the same?". It skips ids,
    timing and environment, so it is not a tamper seal over the whole file.
    """

    api_version: Literal["pyagent/control/v1"] = CONTROL_API_VERSION
    scenario_id: Identifier
    adapter_name: Identifier
    adapter_version: str | None = None
    events: tuple[ControlEvent, ...] = ()
    result_digest: Digest | None = None
    """Digest of the canonical JSON of the output."""
    output_shape: JsonValue = None
    """The output's structure with every value removed; see ``shape.output_shape``."""
    output_schema_digest: Digest | None = None
    """Digest of ``output_shape``; present exactly when the shape is."""
    compile_diagnostics: tuple[DiagnosticEvidence, ...] = ()
    unavailable: tuple[EvidenceCategory, ...] = ()
    """Evidence the probe could not observe. Absence here is not proof of absence."""
    environment: EnvironmentEvidence
    attachments: tuple[EvidenceAttachment, ...] = ()
    canonical_digest: Digest

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        ids = [event.event_id for event in self.events]
        if len(set(ids)) != len(ids):
            raise ValueError("two events share an event_id")
        for event in self.events:
            if (event.run.scenario_id, event.run.adapter_name) != (
                self.scenario_id,
                self.adapter_name,
            ):
                raise ValueError(f"event {event.event_id!r} belongs to another scenario or adapter")
        if (self.output_shape is None) != (self.output_schema_digest is None) or (
            self.output_shape is not None and digest(self.output_shape) != self.output_schema_digest
        ):
            raise ValueError("output_schema_digest must be the digest of output_shape")
        # Also rejects dangling and cyclic causal links.
        expected = self._expected_digest()
        if self.canonical_digest != expected:
            raise ValueError("canonical_digest does not match the evidence")
        return self

    def _expected_digest(self) -> str:
        return compute_canonical_digest(
            scenario_id=self.scenario_id,
            adapter_name=self.adapter_name,
            events=self.events,
            result_digest=self.result_digest,
            output_shape=self.output_shape,
            compile_diagnostics=self.compile_diagnostics,
            attachments=self.attachments,
            unavailable=self.unavailable,
        )

    @classmethod
    def seal(
        cls,
        *,
        scenario_id: str,
        adapter_name: str,
        environment: EnvironmentEvidence,
        adapter_version: str | None = None,
        events: tuple[ControlEvent, ...] = (),
        result_digest: str | None = None,
        output_shape: JsonValue = None,
        compile_diagnostics: tuple[DiagnosticEvidence, ...] = (),
        unavailable: tuple[EvidenceCategory, ...] = (),
        attachments: tuple[EvidenceAttachment, ...] = (),
    ) -> Self:
        """Build a bundle and compute its ``canonical_digest``."""
        # Validate first, so the digest covers the values the bundle will hold.
        events = tuple(CONTROL_EVENT.validate_python(e) for e in events)
        compile_diagnostics = tuple(
            DiagnosticEvidence.model_validate(d) for d in compile_diagnostics
        )
        attachments = tuple(EvidenceAttachment.model_validate(a) for a in attachments)
        unavailable = tuple(EvidenceCategory(c) for c in unavailable)
        return cls(
            scenario_id=scenario_id,
            adapter_name=adapter_name,
            adapter_version=adapter_version,
            events=events,
            result_digest=result_digest,
            output_shape=output_shape,
            output_schema_digest=None if output_shape is None else digest(output_shape),
            compile_diagnostics=compile_diagnostics,
            unavailable=unavailable,
            environment=environment,
            attachments=attachments,
            canonical_digest=compute_canonical_digest(
                scenario_id=scenario_id,
                adapter_name=adapter_name,
                events=events,
                result_digest=result_digest,
                output_shape=output_shape,
                compile_diagnostics=compile_diagnostics,
                attachments=attachments,
                unavailable=unavailable,
            ),
        )
