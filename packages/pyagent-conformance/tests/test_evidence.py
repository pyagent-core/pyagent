from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import EventKind, EvidenceAttachment, EvidenceBundle


def test_bundle_round_trips_through_json(make_event: Any, seal: Any) -> None:
    bundle = seal(
        make_event(EventKind.RUN_STARTED, "start"),
        make_event(EventKind.RUN_COMPLETED, "end", "start", sequence=1),
        compile_diagnostics=({"code": "unsupported.recovery", "path": "workflows.main"},),
        attachments=({"name": "raw", "media_type": "text/plain", "content_digest": digest("x")},),
    )
    assert EvidenceBundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_edited_evidence_is_rejected(make_event: Any, seal: Any) -> None:
    bundle = seal(make_event(EventKind.EFFECT_COMMITTED, "c1"))
    data = json.loads(bundle.model_dump_json())
    data["events"][0]["effect"]["commit_count"] = 2
    with pytest.raises(ValidationError, match="canonical_digest does not match"):
        EvidenceBundle.model_validate(data)


def test_duplicate_event_ids_are_rejected(make_event: Any, seal: Any) -> None:
    event = make_event(EventKind.RUN_STARTED, "same")
    with pytest.raises((ValidationError, ValueError)):
        seal(event, event)


@pytest.mark.parametrize("causes", [("missing",), ("end",)], ids=["dangling", "cycle"])
def test_broken_causal_links_are_rejected(
    causes: tuple[str, ...], make_event: Any, seal: Any
) -> None:
    start = make_event(EventKind.RUN_STARTED, "start", *causes)
    end = make_event(EventKind.RUN_COMPLETED, "end", "start")
    with pytest.raises(ValueError, match="caus"):
        seal(start, end)


@pytest.mark.parametrize("field", ["scenario_id", "adapter_name"])
def test_foreign_event_is_rejected(field: str, make_event: Any, seal: Any) -> None:
    with pytest.raises(ValidationError, match="belongs to another"):
        seal(make_event(EventKind.RUN_STARTED), **{field: "other"})


def test_attachment_content_must_match_its_digest() -> None:
    EvidenceAttachment(
        name="ok", media_type="application/json", content_digest=digest([1]), content=[1]
    )
    with pytest.raises(ValidationError, match="does not match"):
        EvidenceAttachment(
            name="bad", media_type="application/json", content_digest=digest([1]), content=[2]
        )


class TestOutputShape:
    def test_digest_is_derived_from_the_shape(self, make_event: Any, seal: Any) -> None:
        shape = {"type": "string"}
        bundle = seal(make_event(EventKind.RUN_STARTED, "s"), output_shape=shape)
        assert bundle.output_shape == shape
        assert bundle.output_schema_digest == digest(shape)

    def test_no_shape_no_digest(self, make_event: Any, seal: Any) -> None:
        bundle = seal(make_event(EventKind.RUN_STARTED, "s"))
        assert bundle.output_shape is None and bundle.output_schema_digest is None

    def test_the_shape_is_part_of_the_canonical_digest(self, make_event: Any, seal: Any) -> None:
        event = make_event(EventKind.RUN_STARTED, "s")
        assert (
            seal(event, output_shape={"type": "string"}).canonical_digest
            != seal(event, output_shape={"type": "integer"}).canonical_digest
            != seal(event).canonical_digest
        )

    @pytest.mark.parametrize(
        "tamper",
        [
            {"output_schema_digest": None},
            {"output_shape": {"type": "integer"}},
            {"output_shape": None, "output_schema_digest": None},
        ],
    )
    def test_shape_and_digest_cannot_disagree(
        self, tamper: dict[str, Any], make_event: Any, seal: Any
    ) -> None:
        bundle = seal(make_event(EventKind.RUN_STARTED, "s"), output_shape={"type": "string"})
        data = json.loads(bundle.model_dump_json()) | tamper
        with pytest.raises(ValidationError):
            EvidenceBundle.model_validate(data)

    def test_a_digest_without_a_shape_is_rejected(self, make_event: Any, seal: Any) -> None:
        bundle = seal(make_event(EventKind.RUN_STARTED, "s"))
        data = json.loads(bundle.model_dump_json()) | {"output_schema_digest": digest("x")}
        with pytest.raises(ValidationError, match="digest of output_shape"):
            EvidenceBundle.model_validate(data)


class TestGroundTruth:
    def effects(self) -> Any:
        from pyagent_conformance.models.ground_truth import GroundTruthEffects, ObservedEffect

        return GroundTruthEffects(
            effects=(ObservedEffect(operation="pay", idempotency_key="k", commits=2),)
        )

    def test_round_trips_through_an_attachment(self) -> None:
        from pyagent_conformance.models.ground_truth import GroundTruthEffects

        attachment = self.effects().to_attachment()
        assert attachment.content_digest == digest(attachment.content)
        assert GroundTruthEffects.from_attachments((attachment,)) == self.effects()

    def test_absent_without_the_attachment(self) -> None:
        from pyagent_conformance.models.ground_truth import GroundTruthEffects

        other = EvidenceAttachment(name="raw", media_type="text/plain", content_digest=digest("x"))
        assert GroundTruthEffects.from_attachments(()) is None
        assert GroundTruthEffects.from_attachments((other,)) is None

    def test_negative_commit_counts_are_rejected(self) -> None:
        from pyagent_conformance.models.ground_truth import ObservedEffect

        with pytest.raises(ValidationError):
            ObservedEffect(operation="pay", idempotency_key="k", commits=-1)

    def test_ground_truth_is_part_of_the_digest(self, make_event: Any, seal: Any) -> None:
        from pyagent_conformance.models.ground_truth import GroundTruthEffects

        event = make_event(EventKind.RUN_STARTED, "s")
        with_truth = seal(event, attachments=(self.effects().to_attachment(),))
        without = seal(event, attachments=(GroundTruthEffects().to_attachment(),))
        assert with_truth.canonical_digest != without.canonical_digest
