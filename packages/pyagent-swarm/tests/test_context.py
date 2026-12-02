"""Tests for pyagent_swarm.context (component B, plan section 12)."""

from __future__ import annotations

from pyagent_swarm.context import (
    ChildContext,
    ContextItem,
    Obligations,
    Sensitivity,
    TrustLevel,
    build_child_context,
    redact,
    summarize_result,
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
