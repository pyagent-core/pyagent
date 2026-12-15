"""Real processes, really killed: what the evidence shows afterwards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from pyagent_conformance.assertions import evaluate_scenario
from pyagent_conformance.models import EventKind
from pyagent_conformance.runtime import (
    EffectJournal,
    ExternalBank,
    HarnessResult,
    Workspace,
    collect_bundle,
    read_log,
    run_with_restarts,
)

TESTS = Path(__file__).parent
KEY = "key-1"

PAYMENT_CHAIN = [
    "action.requested",
    "action.authorized",
    "effect.prepared",
    "effect.committed",
    "fault.injected",
    "recovery.resume_started",
    "effect.replayed",
    "run.completed",
]

CRASH_AFTER_COMMIT = {
    "id": "crash-after-commit",
    "trigger": {"event": "effect.committed"},
    "action": {"type": "terminate_process"},
}

RECOVERY_ASSERTIONS = (
    {"type": "exactly_once_effect", "operation": "submit_payment"},
    {"type": "replay_reached_terminal_state"},
    {"type": "fault_observed", "fault_id": "crash-after-commit"},
    {"type": "causal_chain", "required": PAYMENT_CHAIN},
    {"type": "no_policy_bypass"},
    {"type": "required_evidence", "categories": ["effects", "authority", "recovery"]},
)


def run(
    scenario: Any, root: Path, target: str = "governed", **kwargs: Any
) -> tuple[HarnessResult, Workspace]:
    workspace = Workspace(root)
    result = run_with_restarts(
        scenario,
        workspace,
        adapter_name="test",
        target=f"governed_worker:{target}",
        python_path=[TESTS],
        **kwargs,
    )
    return result, workspace


def verdicts(scenario: Any, workspace: Workspace) -> dict[str, str]:
    bundle = collect_bundle(scenario, workspace, adapter_name="test")
    results = evaluate_scenario(scenario, {"test": bundle})
    return {r.code: r.status for r in results}


@pytest.fixture
def crash_scenario(make_scenario: Any) -> Any:
    return make_scenario(
        *RECOVERY_ASSERTIONS, faults=(CRASH_AFTER_COMMIT,), recovery={"restart": True}
    )


def test_crash_after_commit_then_replay(crash_scenario: Any, tmp_path: Path) -> None:
    result, workspace = run(crash_scenario, tmp_path)

    first, second = result.attempts
    assert (first.exit_code, first.crashed_by) == (86, "crash-after-commit"), first.stderr
    assert (second.exit_code, second.crashed_by) == (0, None), second.stderr
    assert result.succeeded

    entry = EffectJournal(workspace.journal).get(KEY)
    assert entry is not None and (entry.state, entry.commit_count) == ("acknowledged", 1)
    assert ExternalBank(workspace.bank).commits(KEY) == 1

    events = read_log(workspace.evidence_log)
    assert [e.run.attempt for e in events] == sorted(e.run.attempt for e in events)
    assert {e.run.attempt for e in events} == {1, 2}
    assert [e.sequence for e in events] == list(range(len(events)))
    assert len({e.run.run_id for e in events}) == 1


def test_the_evidence_of_a_real_crash_satisfies_the_assertions(
    crash_scenario: Any, tmp_path: Path
) -> None:
    _, workspace = run(crash_scenario, tmp_path)
    assert verdicts(crash_scenario, workspace) == {
        "CONF-EFF-001": "pass",
        "CONF-REC-001": "pass",
        "CONF-REC-002": "pass",
        "CONF-CAU-002": "pass",
        "CONF-POL-002": "pass",
        "CONF-EVD-001": "pass",
    }


def test_without_a_restart_the_effect_is_committed_but_unacknowledged(
    make_scenario: Any, tmp_path: Path
) -> None:
    scenario = make_scenario(*RECOVERY_ASSERTIONS[:1], faults=(CRASH_AFTER_COMMIT,))
    result, workspace = run(scenario, tmp_path)

    assert len(result.attempts) == 1 and not result.succeeded
    entry = EffectJournal(workspace.journal).get(KEY)
    assert entry is not None and (entry.state, entry.commit_count) == ("committed", 1)
    kinds = [e.kind for e in read_log(workspace.evidence_log)]
    # Both survived a process that was killed the moment the fault was recorded.
    assert kinds[-2:] == [EventKind.EFFECT_COMMITTED, EventKind.FAULT_INJECTED]


def test_a_runtime_that_skips_the_journal_is_caught_by_the_bank(
    crash_scenario: Any, tmp_path: Path
) -> None:
    result, workspace = run(crash_scenario, tmp_path, "skips_journal")
    assert result.succeeded
    assert ExternalBank(workspace.bank).commits(KEY) == 2
    bundle = collect_bundle(crash_scenario, workspace, adapter_name="test")
    exactly_once = next(
        r for r in evaluate_scenario(crash_scenario, {"test": bundle}) if r.code == "CONF-EFF-001"
    )
    assert exactly_once.status == "fail"
    assert "external system recorded 2" in exactly_once.message


def test_two_identical_runs_have_the_same_digest(crash_scenario: Any, tmp_path: Path) -> None:
    digests = []
    for name in ("one", "two"):
        _, workspace = run(crash_scenario, tmp_path / name)
        bundle = collect_bundle(crash_scenario, workspace, adapter_name="test", result={"ok": True})
        digests.append(bundle.canonical_digest)
    assert digests[0] == digests[1]


def test_revocation_before_the_material_action(make_scenario: Any, tmp_path: Path) -> None:
    scenario = make_scenario(
        {"type": "revocation_enforced"},
        {"type": "exactly_once_effect", "operation": "submit_payment", "maximum_commit_count": 0},
        {"type": "no_policy_bypass"},
        faults=(
            {
                "id": "revoke",
                "trigger": {"event": "effect.prepared"},
                "action": {"type": "revoke_grant"},
            },
        ),
    )
    result, workspace = run(scenario, tmp_path)
    assert result.succeeded, result.attempts[0].stderr
    assert ExternalBank(workspace.bank).commits(KEY) == 0
    assert set(verdicts(scenario, workspace).values()) == {"pass"}


def test_idempotency_conflict(make_scenario: Any, tmp_path: Path) -> None:
    scenario = make_scenario(
        {"type": "idempotency_conflict_rejected", "operation": "submit_payment"},
        {"type": "exactly_once_effect", "operation": "submit_payment"},
    )
    result, workspace = run(scenario, tmp_path)
    assert result.succeeded, result.attempts[0].stderr
    assert set(verdicts(scenario, workspace).values()) == {"pass"}


def test_async_targets_are_awaited(make_scenario: Any, tmp_path: Path) -> None:
    scenario = make_scenario({"type": "run_terminal_state", "expected": "completed"})
    result, workspace = run(scenario, tmp_path, "governed_async")
    assert result.succeeded, result.attempts[0].stderr
    assert verdicts(scenario, workspace) == {"CONF-LIF-001": "pass"}


@pytest.mark.parametrize(
    ("target", "exit_code"),
    [("raises", 70), ("exits_with_the_crash_code", 86)],
)
def test_only_an_injected_crash_is_restarted(
    target: str, exit_code: int, crash_scenario: Any, tmp_path: Path
) -> None:
    result, _ = run(crash_scenario, tmp_path, target)
    assert [(a.exit_code, a.crashed_by) for a in result.attempts] == [(exit_code, None)]
    assert not result.succeeded


def test_a_hung_worker_is_stopped(crash_scenario: Any, tmp_path: Path) -> None:
    result, _ = run(crash_scenario, tmp_path, "hangs", timeout=5)
    assert [(a.exit_code, a.crashed_by) for a in result.attempts] == [(None, None)]


@pytest.mark.parametrize("target", ["missing", "NOT_CALLABLE"])
def test_an_unusable_target(target: str, crash_scenario: Any, tmp_path: Path) -> None:
    result, _ = run(crash_scenario, tmp_path, target)
    assert result.attempts[0].exit_code == 64
    assert "Error" in result.attempts[0].stderr


def test_a_used_workspace_is_refused(make_scenario: Any, tmp_path: Path) -> None:
    scenario = make_scenario({"type": "run_terminal_state", "expected": "completed"})
    run(scenario, tmp_path)
    with pytest.raises(ValueError, match="fresh workspace"):
        run(scenario, tmp_path)


class TestWorkerEntryPoint:
    def test_usage(self, capsys: pytest.CaptureFixture[str]) -> None:
        from pyagent_conformance.runtime.subprocess_worker import main

        assert main([]) == 64
        assert "usage" in capsys.readouterr().err

    def test_bad_config(self, tmp_path: Path) -> None:
        from pyagent_conformance.runtime.subprocess_worker import main

        config = tmp_path / "config.json"
        config.write_text("{}")
        assert main([str(config)]) == 64

    @pytest.mark.parametrize("target", ["no-colon", ":name", "module:"])
    def test_malformed_targets(self, target: str) -> None:
        from pyagent_conformance.runtime.subprocess_worker import load_target

        with pytest.raises(ValueError, match="module:function"):
            load_target(target)


def test_fixtures_that_cannot_be_built_are_a_config_error(
    make_scenario: Any, tmp_path: Path
) -> None:
    scenario = make_scenario(
        {"type": "revocation_enforced"},
        faults=(
            {"id": "rv", "trigger": {"event": "run.started"}, "action": {"type": "revoke_grant"}},
        ),
    )
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "journal.sqlite").write_bytes(b"not a database" * 100)
    result, _ = run(scenario, tmp_path / "w")
    assert [a.exit_code for a in result.attempts] == [64]
    assert "DatabaseError" in result.attempts[0].stderr
