"""Tests for pyagent_swarm.context (component B, plan section 12)."""

from __future__ import annotations

import pytest

from pyagent_swarm.context import (
    ArtifactRef,
    ChildContext,
    CompressedContext,
    ContextItem,
    ObligationRegistry,
    Obligations,
    Sensitivity,
    TrustLevel,
    build_child_context,
    check_artifact_access,
    compress_context,
    redact,
    summarize_result,
    verify_preserved,
)
from pyagent_swarm.contracts import Task


def _task(task_id: str = "child_1", tenant: str = "tenant_1") -> Task:
    return Task(id=task_id, run_id="run_1", tenant=tenant)


def _parent_context() -> ChildContext:
    return ChildContext(
        task_id="parent_1",
        tenant="tenant_1",
        task_input={"question": "parent question"},
        evidence=[
            ContextItem(
                content="parent secret evidence",
                source="parent-notes",
                sensitivity=Sensitivity.RESTRICTED,
                trust=TrustLevel.TRUSTED,
            ),
            ContextItem(
                content="parent public evidence",
                source="parent-notes",
                sensitivity=Sensitivity.PUBLIC,
                trust=TrustLevel.TRUSTED,
            ),
        ],
        constraints=["parent constraint"],
        artifact_refs=["artifact://parent/1"],
        sensitivity=Sensitivity.RESTRICTED,
    )


# ---------------------------------------------------------------------------
# build_child_context: isolation by default
# ---------------------------------------------------------------------------


def test_child_context_isolated_by_default() -> None:
    parent = _parent_context()
    selected = [
        ContextItem(
            content="selected evidence",
            source="retrieval",
            sensitivity=Sensitivity.INTERNAL,
            trust=TrustLevel.PEER,
        )
    ]
    child = build_child_context(
        parent,
        _task(),
        {"question": "child question"},
        selected_evidence=selected,
        constraints=["child constraint"],
        artifact_refs=["artifact://child/1"],
    )
    # Only the selected evidence reaches the child; parent evidence
    # (including the restricted item) is not leaked.
    assert [item.content for item in child.evidence] == ["selected evidence"]
    assert child.constraints == ["child constraint"]
    assert child.artifact_refs == ["artifact://child/1"]
    assert child.task_input == {"question": "child question"}
    assert child.task_id == "child_1"
    assert child.tenant == "tenant_1"
    assert child.sensitivity == Sensitivity.INTERNAL
    assert child.provenance == {
        "parent_task_id": "parent_1",
        "inherit_full_history": False,
    }


def test_child_context_without_parent() -> None:
    child = build_child_context(None, _task(), {"question": "root?"})
    assert child.evidence == []
    assert child.sensitivity == Sensitivity.PUBLIC
    assert child.provenance == {
        "parent_task_id": None,
        "inherit_full_history": False,
    }


def test_child_context_inherit_full_history_is_explicit() -> None:
    parent = _parent_context()
    selected = [
        ContextItem(
            content="selected evidence",
            source="retrieval",
            sensitivity=Sensitivity.PUBLIC,
            trust=TrustLevel.PEER,
        )
    ]
    child = build_child_context(
        parent,
        _task(),
        {"question": "child question"},
        selected_evidence=selected,
        inherit_full_history=True,
    )
    assert [item.content for item in child.evidence] == [
        "parent secret evidence",
        "parent public evidence",
        "selected evidence",
    ]
    assert child.constraints == ["parent constraint"]
    assert child.artifact_refs == ["artifact://parent/1"]
    assert child.sensitivity == Sensitivity.RESTRICTED
    assert child.provenance["inherit_full_history"] is True
    assert child.provenance["parent_task_id"] == "parent_1"


def test_child_context_copies_inputs() -> None:
    task_input = {"question": "q"}
    child = build_child_context(None, _task(), task_input)
    task_input["question"] = "mutated"
    assert child.task_input == {"question": "q"}


# ---------------------------------------------------------------------------
# redact
# ---------------------------------------------------------------------------


def test_redact_by_sensitivity() -> None:
    public = ContextItem("pub", "s", Sensitivity.PUBLIC)
    internal = ContextItem("int", "s", Sensitivity.INTERNAL)
    sensitive = ContextItem("sen", "s", Sensitivity.SENSITIVE)
    restricted = ContextItem("res", "s", Sensitivity.RESTRICTED)

    assert redact(public, Sensitivity.PUBLIC) is public
    assert redact(internal, Sensitivity.PUBLIC) is None
    assert redact(internal, Sensitivity.INTERNAL) is internal
    assert redact(sensitive, Sensitivity.INTERNAL) is None
    assert redact(sensitive, Sensitivity.SENSITIVE) is sensitive
    assert redact(restricted, Sensitivity.SENSITIVE) is None
    assert redact(restricted, Sensitivity.RESTRICTED) is restricted


# ---------------------------------------------------------------------------
# summarize_result
# ---------------------------------------------------------------------------


def test_summarize_result_prefers_summary_and_sources() -> None:
    result = summarize_result(
        {"summary": "short answer", "sources": ["a", "b"], "detail": "x"}
    )
    assert result == {"summary": "short answer", "sources": ["a", "b"]}


def test_summarize_result_truncates_to_max_chars() -> None:
    result = summarize_result({"summary": "x" * 1000}, max_chars=500)
    assert result["summary"] == "x" * 500
    assert len(result["summary"]) == 500
    assert result["sources"] == []


def test_summarize_result_falls_back_to_text_then_json() -> None:
    assert summarize_result({"text": "hello"})["summary"] == "hello"
    fallback = summarize_result({"answer": 42})
    assert "42" in fallback["summary"]


# ---------------------------------------------------------------------------
# Obligations
# ---------------------------------------------------------------------------


def test_obligations_defaults() -> None:
    obligations = Obligations(task_id="child_1")
    assert obligations.handles == []
    assert obligations.permissions == frozenset()
    assert obligations.pending_messages == 0
    assert obligations.budget_tokens_remaining == 0
    assert obligations.obligation_ids == []


# ---------------------------------------------------------------------------
# ObligationRegistry: obligations live outside compressed history
# ---------------------------------------------------------------------------


def test_obligation_registry_add_pending_fulfill() -> None:
    registry = ObligationRegistry()
    first = registry.add("child_1", "complete-child", "join child task_9")
    second = registry.add("child_1", "deliver-result", "send the report")
    registry.add("child_2", "settle-usage", "settle receipts")
    assert [o.id for o in registry.pending_for("child_1")] == [first.id, second.id]
    assert registry.pending_for("child_2")[0].kind == "settle-usage"
    assert registry.get(first.id) is first
    assert registry.get("obl_missing") is None
    fulfilled = registry.fulfill(first.id)
    assert fulfilled.status == "fulfilled"
    assert [o.id for o in registry.pending_for("child_1")] == [second.id]
    # Double fulfilment is a caller bug, not a silent no-op.
    with pytest.raises(ValueError, match="not pending"):
        registry.fulfill(first.id)
    with pytest.raises(KeyError):
        registry.fulfill("obl_missing")


def test_obligation_registry_cancel_records_reason() -> None:
    registry = ObligationRegistry()
    obligation = registry.add("child_1", "complete-child", "join child")
    cancelled = registry.cancel(obligation.id, reason="child cancelled")
    assert cancelled.status == "cancelled"
    assert "child cancelled" in cancelled.description
    assert registry.pending_for("child_1") == []
    with pytest.raises(ValueError, match="not pending"):
        registry.cancel(obligation.id)


def test_obligations_snapshot_lists_pending_ids() -> None:
    registry = ObligationRegistry()
    first = registry.add("child_1", "complete-child", "join child")
    registry.add("child_1", "deliver-result", "send the report")
    registry.fulfill(first.id)
    snapshot = registry.obligations_for("child_1")
    assert snapshot.task_id == "child_1"
    assert len(snapshot.obligation_ids) == 1
    assert first.id not in snapshot.obligation_ids


# ---------------------------------------------------------------------------
# Compression provably preserves obligations (Phase 2 acceptance gate)
# ---------------------------------------------------------------------------


def _rich_context() -> ChildContext:
    return ChildContext(
        task_id="child_1",
        tenant="tenant_1",
        task_input={"question": "q"},
        evidence=[
            ContextItem(content="evidence " * 200, source="retrieval"),
            ContextItem(content="more evidence " * 200, source="retrieval"),
        ],
        constraints=["stay on topic"],
        artifact_refs=["artifact://tenant_1/report-1"],
        artifacts=[
            ArtifactRef(
                ref="artifact://tenant_1/report-1",
                digest="abc123",
                owner_tenant="tenant_1",
                provenance={"produced_by": "child_0"},
            )
        ],
    )


def _rich_obligations() -> Obligations:
    return Obligations(
        task_id="child_1",
        handles=["task_9", "task_10"],
        permissions=frozenset({"search", "fetch"}),
        pending_messages=3,
        budget_tokens_remaining=5000,
        obligation_ids=["obl_1", "obl_2"],
    )


def test_context_compression_cannot_remove_pending_task_obligations() -> None:
    """Acceptance gate: obligations survive compression and are recoverable."""
    context = _rich_context()
    before = _rich_obligations()
    compressed = compress_context(context, before, max_chars=50)
    assert isinstance(compressed, CompressedContext)
    # The evidence was compressed hard: the summary fits the budget.
    assert len(compressed.summary) <= 50
    # But nothing obligation-bearing changed.
    assert verify_preserved(before, compressed) == []
    recovered = compressed.obligations
    assert recovered.handles == ["task_9", "task_10"]
    assert recovered.permissions == frozenset({"search", "fetch"})
    assert recovered.pending_messages == 3
    assert recovered.budget_tokens_remaining == 5000
    assert recovered.obligation_ids == ["obl_1", "obl_2"]
    # Artifact references survive compression too: they are
    # references, not content.
    assert compressed.artifact_refs == ["artifact://tenant_1/report-1"]
    assert len(compressed.artifacts) == 1
    assert compressed.artifacts[0].digest == "abc123"


def test_compression_with_zero_budget_keeps_obligations() -> None:
    context = _rich_context()
    before = _rich_obligations()
    compressed = compress_context(context, before, max_chars=0)
    assert compressed.summary == ""
    assert verify_preserved(before, compressed) == []


def test_verify_preserved_reports_each_discrepancy() -> None:
    before = _rich_obligations()
    tampered = Obligations(
        task_id="child_1",
        handles=["task_9"],  # task_10 dropped
        permissions=frozenset({"search"}),
        pending_messages=0,
        budget_tokens_remaining=0,
        obligation_ids=["obl_1"],
    )
    compressed = CompressedContext(
        task_id="child_1",
        tenant="tenant_1",
        summary="",
        obligations=tampered,
    )
    errors = verify_preserved(before, compressed)
    assert any("handles" in e for e in errors)
    assert any("permissions" in e for e in errors)
    assert any("pending_messages" in e for e in errors)
    assert any("budget_tokens_remaining" in e for e in errors)
    assert any("obligation_ids" in e for e in errors)
    assert len(errors) == 5


def test_compress_context_rejects_negative_budget() -> None:
    with pytest.raises(ValueError, match="max_chars"):
        compress_context(_rich_context(), _rich_obligations(), max_chars=-1)


# ---------------------------------------------------------------------------
# Artifact references: provenance, sensitivity, tenant access
# ---------------------------------------------------------------------------


def test_artifact_ref_access_is_tenant_scoped() -> None:
    private = ArtifactRef(
        ref="artifact://tenant_1/report-1",
        digest="abc123",
        owner_tenant="tenant_1",
        access_policy="private",
        sensitivity=Sensitivity.SENSITIVE,
        provenance={"produced_by": "child_0", "source": "research"},
    )
    assert check_artifact_access(private, "tenant_1") is True
    assert check_artifact_access(private, "tenant_2") is False
    shared = ArtifactRef(
        ref="artifact://tenant_1/report-2",
        digest="def456",
        owner_tenant="tenant_1",
        access_policy="shared",
    )
    assert check_artifact_access(shared, "tenant_2") is True


def test_build_child_context_carries_artifact_refs() -> None:
    parent = _parent_context()
    artifact = ArtifactRef(
        ref="artifact://tenant_1/child-1",
        digest="xyz",
        owner_tenant="tenant_1",
        provenance={"produced_by": "parent_1"},
    )
    child = build_child_context(
        parent,
        _task(),
        {"question": "q"},
        artifacts=[artifact],
    )
    assert child.artifacts == [artifact]
    assert child.artifact_refs == []
    # Full-history inheritance merges parent artifacts without duplicates.
    inherited = build_child_context(
        child,
        _task("child_2"),
        {"question": "q2"},
        artifacts=[artifact],
        inherit_full_history=True,
    )
    assert inherited.artifacts == [artifact]
