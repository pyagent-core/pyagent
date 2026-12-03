"""Tests for pyagent_swarm.policy — ledger invariant, admission, limits."""

import pytest

from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    BudgetError,
    ChildLimits,
    RunLimits,
    Task,
)
from pyagent_swarm.policy import AllocationLedger, PolicyEngine, Reservation


def _ledger(**limits_kwargs):
    return AllocationLedger(run_id="run1", limits=RunLimits(**limits_kwargs))


def _definition():
    return AgentDefinition.create(
        namespace="demo",
        name="child",
        version="1",
        backend="deepagents",
        instructions="Do it.",
    )


def test_reserve_and_settle_moves_to_settled():
    ledger = _ledger(total_tokens=1000, total_cost_minor=500)
    ledger.reserve("t1", tokens=300, cost_minor=100)
    assert ledger.reserved_tokens() == 300
    assert ledger.reserved_cost_minor() == 100
    assert ledger.total_tokens() == 300
    ledger.settle("t1", actual_tokens=250, actual_cost_minor=90)
    assert ledger.reserved_tokens() == 0
    assert ledger.settled_tokens == 250
    assert ledger.settled_cost_minor == 90
    assert ledger.total_tokens() == 250
    assert ledger.count_reservations() == 0


def test_reserve_over_budget_raises():
    ledger = _ledger(total_tokens=1000, total_cost_minor=500)
    with pytest.raises(BudgetError):
        ledger.reserve("t1", tokens=1001, cost_minor=0)
    ledger.reserve("t1", tokens=600, cost_minor=400)
    with pytest.raises(BudgetError):
        ledger.reserve("t2", tokens=401, cost_minor=0)
    with pytest.raises(BudgetError):
        ledger.reserve("t2", tokens=0, cost_minor=101)
    assert ledger.count_reservations() == 1


def test_reserve_duplicate_raises():
    ledger = _ledger()
    ledger.reserve("t1", tokens=10, cost_minor=10)
    with pytest.raises(BudgetError):
        ledger.reserve("t1", tokens=10, cost_minor=10)


def test_release_frees_reservation():
    ledger = _ledger(total_tokens=1000, total_cost_minor=500)
    ledger.reserve("t1", tokens=800, cost_minor=400)
    ledger.release("t1")
    assert ledger.reserved_tokens() == 0
    assert ledger.settled_tokens == 0
    # Full budget is available again.
    ledger.reserve("t2", tokens=1000, cost_minor=500)
    ledger.release("missing")  # no-op, no raise


def test_settle_over_budget_records_the_spend_and_blocks_further_admission():
    ledger = _ledger(total_tokens=1000, total_cost_minor=500)
    ledger.reserve("t1", tokens=900, cost_minor=100)
    with pytest.raises(BudgetError):
        ledger.settle("t1", actual_tokens=1001, actual_cost_minor=0)
    assert ledger.settled_tokens == 1001
    assert ledger.count_reservations() == 0  # reservation was consumed by attempt
    with pytest.raises(BudgetError):
        ledger.reserve("t2", tokens=0, cost_minor=0)


def test_check_invariant_directly():
    ledger = _ledger(total_tokens=100, total_cost_minor=100)
    ledger.check_invariant()
    ledger.settled_tokens = 101
    with pytest.raises(BudgetError):
        ledger.check_invariant()


def test_descendant_and_active_counts():
    ledger = _ledger()
    assert ledger.count_descendants() == 0
    assert ledger.count_active_executions() == 0
    assert ledger.record_descendant() == 1
    assert ledger.record_descendant() == 2
    assert ledger.increment_active_executions() == 1
    assert ledger.decrement_active_executions() == 0
    assert ledger.decrement_active_executions() == 0  # never negative


def test_reservation_dataclass():
    r = Reservation(task_id="t1", tokens=5, cost_minor=7)
    assert r.task_id == "t1" and r.tokens == 5 and r.cost_minor == 7


def test_admit_ok():
    engine = PolicyEngine(_ledger())
    engine.admit(None, _definition(), ChildLimits(), depth=1, permissions=frozenset())


def test_admit_depth_exceeded():
    engine = PolicyEngine(_ledger(max_depth=3))
    with pytest.raises(AdmissionError):
        engine.admit(None, _definition(), ChildLimits(), depth=4, permissions=frozenset())


def test_admit_descendant_limit_reached():
    ledger = _ledger(max_descendants=2)
    ledger.record_descendant()
    ledger.record_descendant()
    engine = PolicyEngine(ledger)
    with pytest.raises(AdmissionError):
        engine.admit(None, _definition(), ChildLimits(), depth=1, permissions=frozenset())


def test_admit_nonpositive_child_tokens():
    engine = PolicyEngine(_ledger())
    with pytest.raises(AdmissionError):
        engine.admit(
            None,
            _definition(),
            ChildLimits(max_tokens=0),
            depth=1,
            permissions=frozenset(),
        )


def test_admit_child_deadline_exceeds_parent():
    engine = PolicyEngine(_ledger())
    with pytest.raises(AdmissionError):
        engine.admit(
            Task(id="p", run_id="r1"),
            _definition(),
            ChildLimits(deadline_seconds=300),
            depth=1,
            permissions=frozenset(),
            parent_deadline_seconds=120,
        )
    # Equal deadlines and no parent deadline both pass.
    engine.admit(
        None,
        _definition(),
        ChildLimits(deadline_seconds=120),
        depth=1,
        permissions=frozenset(),
        parent_deadline_seconds=120,
    )
    engine.admit(
        None,
        _definition(),
        ChildLimits(deadline_seconds=300),
        depth=1,
        permissions=frozenset(),
        parent_deadline_seconds=None,
    )


def test_validate_child_limits_capped_to_parent():
    parent = ChildLimits(
        max_tokens=5000,
        max_tool_calls=5,
        max_messages=20,
        max_attempts=1,
        deadline_seconds=100,
    )
    child = ChildLimits(
        max_tokens=20000,
        max_tool_calls=10,
        max_messages=50,
        max_attempts=2,
        deadline_seconds=300,
    )
    capped = PolicyEngine.validate_child_limits(parent, child)
    assert capped.max_tokens == 5000
    assert capped.max_tool_calls == 5
    assert capped.max_messages == 20
    assert capped.max_attempts == 1
    assert capped.deadline_seconds == 100


def test_validate_child_limits_deadline_partial():
    parent = ChildLimits(deadline_seconds=None)
    child = ChildLimits(deadline_seconds=60)
    assert PolicyEngine.validate_child_limits(parent, child).deadline_seconds == 60
    assert (
        PolicyEngine.validate_child_limits(
            ChildLimits(deadline_seconds=30), ChildLimits(deadline_seconds=None)
        ).deadline_seconds
        == 30
    )
    assert (
        PolicyEngine.validate_child_limits(
            ChildLimits(deadline_seconds=None), ChildLimits(deadline_seconds=None)
        ).deadline_seconds
        is None
    )
    # Child below parent is kept as-is.
    capped = PolicyEngine.validate_child_limits(
        ChildLimits(max_tokens=9000), ChildLimits(max_tokens=100)
    )
    assert capped.max_tokens == 100


def test_check_permissions_subset_ok_and_rejection():
    PolicyEngine.check_permissions(frozenset({"read"}), frozenset({"read", "write"}))
    PolicyEngine.check_permissions(frozenset(), frozenset())
    with pytest.raises(AdmissionError):
        PolicyEngine.check_permissions(frozenset({"read", "delete"}), frozenset({"read"}))


# ---------------------------------------------------------------------------
# Registry admission via the policy engine (Phase 2, plan §9)
# ---------------------------------------------------------------------------


def test_policy_admit_requires_live_registration_when_registry_wired():
    from pyagent_swarm.registry import (
        RegistrationRequest,
        Registry,
    )

    definition = _definition()
    registry = Registry(
        approved_definitions=frozenset({definition.digest}),
        allowed_namespaces=frozenset({"demo"}),
    )
    ledger = _ledger()
    engine = PolicyEngine(ledger, registry=registry)
    parent = Task(id="parent_1", run_id="run1", tenant="tenant_1")
    # No registration yet: admission is refused.
    with pytest.raises(AdmissionError, match="no live registration"):
        engine.admit(
            parent,
            definition,
            ChildLimits(max_tokens=100),
            depth=1,
            permissions=frozenset(),
        )
    # Register the agent; admission now passes.
    token = registry.issue_bootstrap("tenant_1")
    registry.register(
        token,
        RegistrationRequest(
            tenant="tenant_1",
            principal="host-1",
            namespace=definition.namespace,
            name=definition.name,
            version=definition.version,
            definition_digest=definition.digest,
            locator="local://child-1",
            protocols=frozenset({"research-report/v1"}),
        ),
    )
    engine.admit(
        parent,
        definition,
        ChildLimits(max_tokens=100),
        depth=1,
        permissions=frozenset(),
    )


def test_policy_admit_without_registry_preserves_phase_1_behaviour():
    ledger = _ledger()
    engine = PolicyEngine(ledger)
    parent = Task(id="parent_1", run_id="run1", tenant="tenant_1")
    engine.admit(
        parent,
        _definition(),
        ChildLimits(max_tokens=100),
        depth=1,
        permissions=frozenset(),
    )
