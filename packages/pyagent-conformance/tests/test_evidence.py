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
