"""Tests for pyagent_swarm.protocols — lifecycle, validation, profile."""

import pytest

from pyagent_swarm.contracts import ProtocolError, Task, TaskState
from pyagent_swarm.protocols import (
    TASK_LIFECYCLE,
    ProtocolStateMachine,
    TaskLifecycle,
    TransitionValidatorRegistry,
    check_completion_gate,
    research_report_v1,
    transition_validators,
    validate_message,
    validate_result,
    validate_schema,
)


def _task(state=TaskState.PENDING, version=0):
    return Task(id="t1", run_id="r1", state=state, state_version=version)


def test_lifecycle_table_shape():
    assert TASK_LIFECYCLE[TaskState.PENDING] == {TaskState.ADMITTED, TaskState.CANCELLED}
    assert TaskState.RUNNING in TASK_LIFECYCLE[TaskState.ADMITTED]
    assert TASK_LIFECYCLE[TaskState.SUCCEEDED] == set()
    assert TASK_LIFECYCLE[TaskState.FAILED] == set()
    assert TASK_LIFECYCLE[TaskState.CANCELLED] == set()
    assert TASK_LIFECYCLE[TaskState.TIMED_OUT] == set()
    assert TASK_LIFECYCLE[TaskState.IN_DOUBT] == {
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.CANCELLED,
    }


def test_legal_transition_returns_new_task_with_bumped_version():
    task = _task(TaskState.PENDING, version=0)
    moved = TaskLifecycle.transition(task, TaskState.ADMITTED, fencing_token="f1")
    assert moved.state is TaskState.ADMITTED
    assert moved.state_version == 1
    assert moved.id == task.id
    # Input task is untouched.
    assert task.state is TaskState.PENDING
    assert task.state_version == 0


def test_full_happy_path():
    task = _task()
    task = TaskLifecycle.transition(task, TaskState.ADMITTED, "f1")
    task = TaskLifecycle.transition(task, TaskState.RUNNING, "f1")
    task = TaskLifecycle.transition(task, TaskState.WAITING, "f1")
    task = TaskLifecycle.transition(task, TaskState.RUNNING, "f1")
    task = TaskLifecycle.transition(task, TaskState.SUCCEEDED, "f1")
    assert task.state is TaskState.SUCCEEDED
    assert task.state_version == 5


def test_illegal_transition_raises():
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(_task(TaskState.PENDING), TaskState.RUNNING, "f1")
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(_task(TaskState.ADMITTED), TaskState.SUCCEEDED, "f1")
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(_task(TaskState.WAITING), TaskState.WAITING, "f1")


def test_terminal_states_reject_any_transition():
    for terminal in (
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.TIMED_OUT,
    ):
        with pytest.raises(ProtocolError):
            TaskLifecycle.transition(_task(terminal), TaskState.RUNNING, "f1")
        with pytest.raises(ProtocolError):
            TaskLifecycle.transition(_task(terminal), TaskState.CANCELLED, "f1")


def test_in_doubt_resolves_but_not_back_to_running():
    task = _task(TaskState.IN_DOUBT)
    resolved = TaskLifecycle.transition(task, TaskState.FAILED, "f1")
    assert resolved.state is TaskState.FAILED
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(_task(TaskState.IN_DOUBT), TaskState.RUNNING, "f1")


def test_expected_version_mismatch_raises():
    task = _task(TaskState.PENDING, version=2)
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(task, TaskState.ADMITTED, "f1", expected_version=1)
    moved = TaskLifecycle.transition(task, TaskState.ADMITTED, "f1", expected_version=2)
    assert moved.state_version == 3


def test_stale_fencing_token_raises():
    task = _task(TaskState.RUNNING)
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(
            task,
            TaskState.SUCCEEDED,
            fencing_token="old",
            current_fencing_token="new",
        )
    moved = TaskLifecycle.transition(
        task,
        TaskState.SUCCEEDED,
        fencing_token="new",
        current_fencing_token="new",
    )
    assert moved.state is TaskState.SUCCEEDED


def test_fencing_check_skipped_when_no_current_token():
    moved = TaskLifecycle.transition(
        _task(TaskState.PENDING), TaskState.ADMITTED, fencing_token="anything"
    )
    assert moved.state is TaskState.ADMITTED


def test_research_profile_shape():
    profile = research_report_v1()
    assert profile.id == "research-report/v1"
    assert profile.version == "1"
    assert profile.required_evidence == ("summary", "sources")
    assert profile.transitions["accepted"] == ("researching",)
    assert profile.transitions["reviewing"] == ("completed",)
    assert profile.transitions["completed"] == ()
    assert profile.input_schema == {"question": {"type": "string", "minLength": 1}}
    assert profile.output_schema["sources"] == {"type": "array", "minItems": 1}
    assert profile.digest
    # Deterministic digest across builds.
    assert research_report_v1().digest == profile.digest


def test_research_profile_validation_passes():
    profile = research_report_v1()
    assert (
        validate_result(
            profile,
            {
                "summary": "Doomscrolling drops with a 60-second pause.",
                "sources": ["https://example.org/study"],
            },
        )
        == []
    )


def test_research_profile_validation_fails_without_sources():
    profile = research_report_v1()
    errors = validate_result(profile, {"summary": "Something."})
    assert any("sources" in e for e in errors)


def test_research_profile_validation_fails_with_empty_sources_and_summary():
    profile = research_report_v1()
    errors = validate_result(profile, {"summary": "  ", "sources": []})
    assert any("summary" in e for e in errors)
    assert any("sources" in e for e in errors)
    errors = validate_result(profile, {})
    assert len(errors) >= 2  # missing summary + missing sources keys/evidence


# ---------------------------------------------------------------------------
# validate_schema: JSON-schema-style validation (Phase 2, plan §10)
# ---------------------------------------------------------------------------


def test_validate_schema_types_required_and_enums():
    schema = {
        "type": "object",
        "required": ["question", "depth"],
        "properties": {
            "question": {"type": "string", "minLength": 1},
            "depth": {"type": "integer", "minimum": 0, "maximum": 3},
            "mode": {"type": "string", "enum": ["fast", "deep"]},
        },
    }
    assert validate_schema(schema, {"question": "q", "depth": 2, "mode": "fast"}) == []
    errors = validate_schema(schema, {"depth": 2})
    assert any("missing required field 'question'" in e for e in errors)
    errors = validate_schema(schema, {"question": "", "depth": 2})
    assert any("minLength" in e for e in errors)
    errors = validate_schema(schema, {"question": "q", "depth": 4})
    assert any("maximum" in e for e in errors)
    errors = validate_schema(schema, {"question": "q", "depth": 2, "mode": "slow"})
    assert any("not one of" in e for e in errors)
    errors = validate_schema(schema, {"question": "q", "depth": True})
    assert any("expected integer" in e for e in errors)
    errors = validate_schema(schema, {"question": "q", "depth": 2.5})
    assert any("expected integer" in e for e in errors)


def test_validate_schema_arrays_and_nested_objects():
    schema = {
        "type": "object",
        "required": ["sources"],
        "properties": {
            "sources": {
                "type": "array",
                "minItems": 1,
                "maxItems": 3,
                "items": {"type": "string", "minLength": 5},
            },
        },
    }
    assert validate_schema(schema, {"sources": ["https://a.org"]}) == []
    assert any("minItems" in e for e in validate_schema(schema, {"sources": []}))
    assert any("maxItems" in e for e in validate_schema(schema, {"sources": ["a", "b", "c", "d"]}))
    errors = validate_schema(schema, {"sources": ["ok"]})
    assert any("minLength" in e for e in errors)
    assert any("$.sources[0]" in e for e in errors)


def test_validate_schema_reports_paths():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "object", "properties": {"b": {"type": "string"}}}},
    }
    errors = validate_schema(schema, {"a": {"b": 3}})
    assert errors == ["$.a.b: expected string, got integer"]


# ---------------------------------------------------------------------------
# validate_message
# ---------------------------------------------------------------------------


def test_validate_message_against_profile_message_schemas():
    profile = research_report_v1()
    assert validate_message(profile, "question", {"question": "Why?"}) == []
    errors = validate_message(profile, "question", {"question": ""})
    assert any("minLength" in e for e in errors)
    errors = validate_message(profile, "question", {})
    assert any("missing required field 'question'" in e for e in errors)
    assert (
        validate_message(
            profile,
            "report",
            {"summary": "done", "sources": ["https://example.org"]},
        )
        == []
    )
    errors = validate_message(profile, "report", {"summary": "done", "sources": []})
    assert any("minItems" in e for e in errors)


def test_validate_message_unknown_kind_rejected():
    profile = research_report_v1()
    errors = validate_message(profile, "teleport", {"x": 1})
    assert any("unknown message kind" in e for e in errors)


def test_validate_message_kind_without_schema_accepted():
    # "research" has no declared message schema: the profile chose
    # not to constrain it, which is not the same as validating it.
    profile = research_report_v1()
    assert validate_message(profile, "research", {"anything": True}) == []


# ---------------------------------------------------------------------------
# TransitionValidatorRegistry: registered, reviewed code only (plan §10)
# ---------------------------------------------------------------------------


def test_transition_validator_registry_runs_registered_code():
    registry = TransitionValidatorRegistry()
    registry.register(
        "p/v1",
        "reviewing",
        "completed",
        lambda ctx, ev: ["no evidence"] if not ev.get("summary") else [],
    )
    assert registry.validate("p/v1", "reviewing", "completed", {}, {}) == ["no evidence"]
    assert registry.validate("p/v1", "reviewing", "completed", {}, {"summary": "done"}) == []
    # Unregistered transitions are unconstrained by validators.
    assert registry.validate("p/v1", "accepted", "researching", {}, {}) == []
    assert registry.registered_transitions() == [("p/v1", "reviewing", "completed")]


def test_transition_validator_registry_rejects_non_callable_descriptions():
    registry = TransitionValidatorRegistry()
    # An agent-supplied protocol description (a dict, a string, a
    # schema) must never become an executable validator.
    for not_code in (
        {"type": "object", "required": ["summary"]},
        "require summary",
        ["summary"],
    ):
        with pytest.raises(TypeError, match="callable"):
            registry.register("p/v1", "reviewing", "completed", not_code)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# ProtocolStateMachine + completion gates (plan §10)
# ---------------------------------------------------------------------------


def _machine():
    return ProtocolStateMachine(research_report_v1())


def test_protocol_state_machine_happy_path():
    machine = _machine()
    state = machine.transition("accepted", "researching")
    state = machine.transition(state, "evidence_ready")
    state = machine.transition(state, "reviewing")
    state = machine.transition(
        state,
        "completed",
        evidence={"summary": "done", "sources": ["https://example.org"]},
    )
    assert state == "completed"
    assert machine.allowed_transitions("completed") == ()


def test_invalid_lifecycle_transition_rejected_deterministically():
    machine = _machine()
    with pytest.raises(ProtocolError, match="illegal protocol transition"):
        machine.transition("accepted", "reviewing")
    with pytest.raises(ProtocolError, match="illegal protocol transition"):
        machine.transition("accepted", "completed")
    # Deterministic: the same illegal transition always raises the
    # same error.
    with pytest.raises(ProtocolError) as first:
        machine.transition("accepted", "reviewing")
    with pytest.raises(ProtocolError) as second:
        machine.transition("accepted", "reviewing")
    assert str(first.value) == str(second.value)
    # Terminal state has no outgoing transitions.
    with pytest.raises(ProtocolError):
        machine.transition("completed", "reviewing")


def test_completion_transition_fails_when_required_evidence_absent():
    machine = _machine()
    state = "reviewing"
    with pytest.raises(ProtocolError, match="missing required evidence"):
        machine.transition(state, "completed", evidence={})
    with pytest.raises(ProtocolError, match="missing required evidence"):
        machine.transition(state, "completed", evidence={"summary": "done"})
    with pytest.raises(ProtocolError, match="must not be empty"):
        machine.transition(state, "completed", evidence={"summary": "done", "sources": []})
    with pytest.raises(ProtocolError, match="non-empty string"):
        machine.transition(
            state,
            "completed",
            evidence={"summary": "   ", "sources": ["https://example.org"]},
        )


def test_check_completion_gate_reports_each_missing_key():
    profile = research_report_v1()
    errors = check_completion_gate(profile, {})
    assert len(errors) == 2
    assert all("missing required evidence" in e for e in errors)
    assert (
        check_completion_gate(profile, {"summary": "done", "sources": ["https://example.org"]})
        == []
    )


def test_module_level_research_completion_validator_registered():
    assert ("research-report/v1", "reviewing", "completed") in (
        transition_validators.registered_transitions()
    )
    errors = transition_validators.validate("research-report/v1", "reviewing", "completed", {}, {})
    assert errors
    assert (
        transition_validators.validate(
            "research-report/v1",
            "reviewing",
            "completed",
            {},
            {"summary": "done", "sources": ["https://example.org"]},
        )
        == []
    )
