"""Tests for pyagent_swarm.contracts — digests, immutability, enums, errors."""

import pytest

from pyagent_swarm.contracts import (
    A2A_UNSUPPORTED,
    MCP_UNSUPPORTED,
    AgentDefinition,
    AgentRegistration,
    AttemptState,
    BudgetError,
    Capability,
    ChildLimits,
    EffectStatus,
    IdempotencyConflict,
    RunLimits,
    SettlementStatus,
    SwarmError,
    Task,
    TaskHandle,
    TaskResult,
    TaskState,
    UnsupportedCapabilityError,
    canonical_digest,
    new_id,
    utcnow,
)


def test_canonical_digest_deterministic_and_order_insensitive():
    a = canonical_digest({"b": 1, "a": [1, 2]})
    b = canonical_digest({"a": [1, 2], "b": 1})
    assert a == b
    assert len(a) == 64
    assert canonical_digest({"a": 1}) != canonical_digest({"a": 2})


def test_new_id_prefix_and_uniqueness():
    first, second = new_id("task"), new_id("task")
    assert first.startswith("task_") and len(first) == len("task_") + 12
    assert first != second


def test_utcnow_is_timezone_aware_utc():
    now = utcnow()
    assert now.tzinfo is not None
    assert now.utcoffset().total_seconds() == 0


def test_agent_definition_digest_deterministic():
    d1 = AgentDefinition.create(
        namespace="demo",
        name="researcher",
        version="1",
        backend="deepagents",
        instructions="Research.",
        tools=["search"],
        protocols=["research-report/v1"],
    )
    d2 = AgentDefinition.create(
        namespace="demo",
        name="researcher",
        version="1",
        backend="deepagents",
        instructions="Research.",
        tools=["search"],
        protocols=["research-report/v1"],
    )
    assert d1.digest == d2.digest
    assert d1.digest == AgentDefinition.compute_digest(
        "demo", "researcher", "1", "Research.", ("search",), ("research-report/v1",)
    )
    d3 = AgentDefinition.create(
        namespace="demo",
        name="researcher",
        version="1",
        backend="deepagents",
        instructions="Research differently.",
        tools=["search"],
        protocols=["research-report/v1"],
    )
    assert d3.digest != d1.digest


def test_agent_definition_frozen():
    definition = AgentDefinition.create(
        namespace="demo", name="a", version="1", backend="b", instructions="x"
    )
    with pytest.raises(AttributeError):
        definition.name = "other"  # type: ignore[misc]


def test_task_handle_frozen():
    handle = TaskHandle(task_id="t1", run_id="r1", tenant="acme")
    with pytest.raises(AttributeError):
        handle.task_id = "t2"  # type: ignore[misc]


def test_task_state_values():
    assert TaskState.PENDING.value == "pending"
    assert TaskState.IN_DOUBT.value == "in_doubt"
    assert TaskState("succeeded") is TaskState.SUCCEEDED
    assert AttemptState.FENCED.value == "fenced"
    assert SettlementStatus.DISPUTED.value == "disputed"
    assert EffectStatus.COMPENSATED.value == "compensated"


def test_capability_values():
    assert Capability.SPAWN_ADMISSION.value == "spawn_admission"
    assert Capability.EXECUTION_FENCING.value == "execution_fencing"
    assert len(Capability) == 7


def test_error_hierarchy():
    assert issubclass(BudgetError, SwarmError)
    err = BudgetError("over budget")
    assert isinstance(err, SwarmError)


def test_idempotency_conflict_fields():
    err = IdempotencyConflict(existing_id="task_abc", message="key reused")
    assert err.existing_id == "task_abc"
    assert err.message == "key reused"
    assert isinstance(err, SwarmError)
    assert "task_abc" in str(err) or "key reused" in str(err)


def test_unsupported_capability_error_fields():
    err = UnsupportedCapabilityError(
        diagnostic_code=A2A_UNSUPPORTED, capability="a2a"
    )
    assert err.diagnostic_code == A2A_UNSUPPORTED
    assert err.capability == "a2a"
    assert isinstance(err, SwarmError)
    assert UnsupportedCapabilityError(
        diagnostic_code=MCP_UNSUPPORTED
    ).capability is None


def test_run_limits_defaults():
    limits = RunLimits()
    assert limits.total_tokens == 100000
    assert limits.max_descendants == 12
    assert limits.max_active_executions == 4
    assert limits.max_attempts_per_task == 2
    assert limits.max_depth == 3
    assert limits.total_cost_minor == 100000
    assert limits.deadline_seconds == 600


def test_child_limits_defaults():
    child = ChildLimits()
    assert child.max_tokens == 20000
    assert child.max_tool_calls == 10
    assert child.max_messages == 50
    assert child.max_attempts == 2
    assert child.deadline_seconds is None


def test_agent_registration_expiry():
    reg = AgentRegistration(
        id="reg1",
        tenant="acme",
        principal="u1",
        definition_digest="abc",
        locator="local://a",
        advertised_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
        verified_capabilities=frozenset(),
        lease_expiry=utcnow(),
    )
    assert reg.is_expired() is True
    reg.lease_expiry = None
    assert reg.is_expired() is False


def test_task_defaults():
    task = Task(id="t1", run_id="r1")
    assert task.state is TaskState.PENDING
    assert task.state_version == 0
    assert task.parent_id is None
    assert task.result is None


def test_task_result_defaults():
    result = TaskResult(task_id="t1")
    assert result.status is TaskState.SUCCEEDED
    assert result.sources == []
    assert result.output == {}
    assert result.usage_receipt_ids == []
