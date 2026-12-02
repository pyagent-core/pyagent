"""Tests for pyagent_swarm.protocols — lifecycle, validation, profile."""

import pytest

from pyagent_swarm.contracts import ProtocolError, Task, TaskState
from pyagent_swarm.protocols import (
    TASK_LIFECYCLE,
    TaskLifecycle,
    research_report_v1,
    validate_result,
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
        TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED,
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
        TaskState.SUCCEEDED, TaskState.FAILED,
        TaskState.CANCELLED, TaskState.TIMED_OUT,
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
        TaskLifecycle.transition(
            task, TaskState.ADMITTED, "f1", expected_version=1
        )
    moved = TaskLifecycle.transition(
        task, TaskState.ADMITTED, "f1", expected_version=2
    )
    assert moved.state_version == 3


def test_stale_fencing_token_raises():
    task = _task(TaskState.RUNNING)
    with pytest.raises(ProtocolError):
        TaskLifecycle.transition(
            task, TaskState.SUCCEEDED, fencing_token="old",
            current_fencing_token="new",
        )
    moved = TaskLifecycle.transition(
        task, TaskState.SUCCEEDED, fencing_token="new",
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
    assert validate_result(profile, {
        "summary": "Doomscrolling drops with a 60-second pause.",
        "sources": ["https://example.org/study"],
    }) == []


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
