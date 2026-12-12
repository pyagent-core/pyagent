from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from pyagent_conformance.loader import (
    MAX_SCENARIO_BYTES,
    ScenarioError,
    load_scenario,
    load_scenario_text,
)
from pyagent_conformance.models.scenario import ConformanceScenario

if TYPE_CHECKING:
    from pathlib import Path

SEQUENTIAL = """
api_version: pyagent/conformance/v1
metadata:
  id: sequential-isolation
  title: Sequential execution preserves stage order and state isolation
mode: blueprint
subject:
  blueprint: ./sequential.yaml
  workflow: main
  input: "Analyze this incident"
adapters:
  include: [pyagent, langgraph]
determinism:
  seed: 42
  model:
    type: scripted
    responses: ["stage-one-output", "stage-two-output"]
assertions:
  - type: run_terminal_state
    expected: completed
  - type: workflow_intent
    expected_pattern: pipeline
  - type: happens_before
    before: agent:first:completed
    after: agent:second:started
  - type: no_state_leakage
    repeat_count: 2
  - type: output_schema
    schema:
      type: string
"""

PAYMENT = """
api_version: pyagent/conformance/v1
metadata:
  id: payment-effect-recovery
  title: Replay after crash does not duplicate the committed payment effect
mode: behavior
subject:
  behavior: governed_effect
adapters:
  include: [pyagent, langgraph]
fixtures:
  authority:
    principal_chain: [treasury-supervisor, payment-reviewer]
    action: submit_payment
    resource: payment/84722
    decision: allow
  effect:
    operation: submit_payment
    resource: payment/84722
    payload: {amount: "125.00", currency: USD}
    idempotency_key: payment-84722-attempt-1
faults:
  - id: crash-after-commit
    trigger: {event: effect.committed, occurrence: 1}
    action: {type: terminate_process}
recovery:
  restart: true
  replay_same_input: true
  replay_same_idempotency_key: true
assertions:
  - type: policy_equivalence
  - type: exactly_once_effect
    operation: submit_payment
    maximum_commit_count: 1
  - type: fault_observed
    fault_id: crash-after-commit
  - type: replay_reached_terminal_state
    expected: completed
  - type: causal_chain
    required:
      - action.requested
      - action.authorized
      - effect.prepared
      - effect.committed
      - fault.injected
      - recovery.resume_started
      - effect.replayed
      - run.completed
"""


def problems_of(text: str, **kwargs: Any) -> list[str]:
    with pytest.raises(ScenarioError) as caught:
        load_scenario_text(text, **kwargs)
    return [str(p) for p in caught.value.problems]


def test_both_documented_scenarios_load(tmp_path: Path) -> None:
    (tmp_path / "sequential.yaml").write_text("name: x\n")
    loaded = load_scenario_text(SEQUENTIAL, base_dir=tmp_path)
    assert loaded.scenario.metadata.id == "sequential-isolation"
    assert loaded.blueprint_digest is not None
    behavior = load_scenario_text(PAYMENT)
    assert behavior.scenario.faults[0].action.exit_code == 86
    assert len(behavior.scenario.assertions) == 5


def test_digest_covers_scenario_and_blueprint(tmp_path: Path) -> None:
    blueprint = tmp_path / "sequential.yaml"
    blueprint.write_text("name: x\n")
    first = load_scenario_text(SEQUENTIAL, base_dir=tmp_path)
    again = load_scenario_text(SEQUENTIAL, base_dir=tmp_path)
    assert first.digest() == again.digest()
    blueprint.write_text("name: y\n")
    assert load_scenario_text(SEQUENTIAL, base_dir=tmp_path).digest() != first.digest()
    reworded = SEQUENTIAL.replace("Analyze this incident", "Analyze that incident")
    assert load_scenario_text(reworded, base_dir=tmp_path).digest() != first.digest()


def test_output_schema_alias_round_trips() -> None:
    scenario = load_scenario_text(SEQUENTIAL).scenario
    again = ConformanceScenario.model_validate(scenario.model_dump(by_alias=True))
    assert again == scenario


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (
            "expected: completed\n  - type: workflow_intent",
            "expected: done\n  - type: workflow_intent",
            "assertions",
        ),
        ("before: agent:first:completed", "before: agent:first:finished", "bad agent selector"),
        ("before: agent:first:completed", "before: nonsense", "unknown event selector"),
        ("mode: blueprint", "mode: behavior", "needs subject.behavior"),
        (
            "api_version: pyagent/conformance/v1",
            "api_version: pyagent/conformance/v2",
            "api_version",
        ),
        ("  seed: 42", "  seed: 42\n  sead: 1", "Extra inputs"),
        ("id: sequential-isolation", "id: Not A Slug", "pattern"),
        ("repeat_count: 2", "repeat_count: 1", "greater than or equal to 2"),
    ],
)
def test_invalid_blueprint_scenarios_name_the_problem(old: str, new: str, expected: str) -> None:
    assert any(expected in p for p in problems_of(SEQUENTIAL.replace(old, new)))


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("fault_id: crash-after-commit", "fault_id: ghost", "unknown fault"),
        ("  restart: true", "  restart: false", "needs recovery.restart"),
        (
            "action: {type: terminate_process}",
            "action: {type: terminate_process, grant_id: g}",
            "grant_id only applies",
        ),
        (
            "action: {type: terminate_process}",
            "action: {type: raise, exit_code: 3}",
            "exit_code only applies",
        ),
        (
            "trigger: {event: effect.committed, occurrence: 1}",
            "trigger: {occurrence: 1}",
            "needs an event",
        ),
        (
            "trigger: {event: effect.committed, occurrence: 1}",
            "trigger: {event: effect.committed, occurrence: 0}",
            "greater than or equal to 1",
        ),
    ],
)
def test_invalid_behavior_scenarios_name_the_problem(old: str, new: str, expected: str) -> None:
    assert any(expected in p for p in problems_of(PAYMENT.replace(old, new)))


def test_assertions_must_match_the_mode() -> None:
    blueprint_with_effect = SEQUENTIAL + "  - type: exactly_once_effect\n    operation: pay\n"
    assert any("needs a behavior scenario" in p for p in problems_of(blueprint_with_effect))
    behavior_with_leakage = PAYMENT + "  - type: no_state_leakage\n"
    assert any("needs a blueprint scenario" in p for p in problems_of(behavior_with_leakage))


def test_blueprint_scenarios_reject_behavior_sections() -> None:
    with_faults = SEQUENTIAL + "faults: []\nrecovery: {restart: true}\n"
    assert any("behavior scenarios only" in p for p in problems_of(with_faults))


def test_behavior_scenarios_need_their_fixtures() -> None:
    bare = (
        PAYMENT.split("fixtures:")[0] + "assertions:\n  - type: fault_observed\n    fault_id: x\n"
    )
    messages = problems_of(bare)
    assert any("needs fixtures" in m for m in messages)


def test_revocation_and_conflict_assertions_need_their_setup() -> None:
    revocation = PAYMENT + "  - type: revocation_enforced\n"
    assert any("needs a revoke_grant fault" in p for p in problems_of(revocation))
    conflict = PAYMENT + "  - type: idempotency_conflict_rejected\n    operation: submit_payment\n"
    assert any("conflicting_payload" in p for p in problems_of(conflict))


def test_duplicate_fault_ids_are_rejected() -> None:
    doubled = PAYMENT.replace(
        "recovery:",
        "  - id: crash-after-commit\n    trigger: {agent: a}\n    action: {type: cancel}\nrecovery:",
    )
    assert any("share an id" in p for p in problems_of(doubled))


def test_unsupported_schema_keywords_are_rejected_not_ignored() -> None:
    text = SEQUENTIAL.replace("type: string", "type: string\n      minLength: 3")
    assert any("minLength" in p and "not supported" in p for p in problems_of(text))


@pytest.mark.parametrize(
    "extra",
    [
        "  - type: required_evidence\n",
        "  - type: required_evidence\n    categories: [usage]\n",
        "  - type: retry_bound\n    minimum: 3\n    maximum: 1\n",
        "  - type: surprise\n",
    ],
)
def test_invalid_assertion_parameters(extra: str) -> None:
    assert problems_of(SEQUENTIAL + extra)


def test_a_scenario_needs_assertions() -> None:
    text = SEQUENTIAL.split("assertions:")[0]
    assert any("assertions" in p for p in problems_of(text))


def test_every_problem_is_listed_once() -> None:
    messages = problems_of(
        SEQUENTIAL.replace("expected: completed", "expected: nope").replace("pipeline", "")
    )
    assert len(messages) == len(set(messages)) >= 2


class TestHostileInput:
    def test_yaml_aliases_are_refused(self) -> None:
        text = "a: &x [1, 2]\nb: *x\n"
        assert any("aliases" in p for p in problems_of(text))

    def test_billion_laughs_is_refused(self) -> None:
        text = "a: &a [x, x]\nb: &b [*a, *a]\nc: &c [*b, *b]\n"
        assert any("aliases" in p for p in problems_of(text))

    def test_duplicate_keys_are_refused(self) -> None:
        assert any("duplicate key" in p for p in problems_of(SEQUENTIAL + "mode: behavior\n"))

    def test_duplicate_keys_in_json_are_refused(self) -> None:
        text = '{"mode": "blueprint", "mode": "behavior"}'
        assert any("duplicate key" in p for p in problems_of(text, as_json=True))

    @pytest.mark.parametrize("text", ["- a\n- b\n", "just a string", ""])
    def test_document_must_be_a_mapping(self, text: str) -> None:
        assert any("mapping" in p for p in problems_of(text))

    def test_broken_yaml_is_reported_not_raised(self) -> None:
        assert any("not valid YAML" in p for p in problems_of("a: [unclosed\n"))

    def test_oversized_input_is_refused(self) -> None:
        assert any("larger than" in p for p in problems_of("a: " + "x" * MAX_SCENARIO_BYTES))

    def test_python_object_tags_are_not_executed(self) -> None:
        text = "a: !!python/object/apply:os.system ['echo hi']\n"
        assert problems_of(text)


class TestBlueprintPath:
    def test_missing_blueprint(self, tmp_path: Path) -> None:
        assert any("no such file" in p for p in problems_of(SEQUENTIAL, base_dir=tmp_path))

    def test_escaping_the_scenario_directory(self, tmp_path: Path) -> None:
        inside = tmp_path / "scenarios"
        inside.mkdir()
        (tmp_path / "secret.yaml").write_text("x")
        text = SEQUENTIAL.replace("./sequential.yaml", "../secret.yaml")
        assert any(
            "inside the scenario's directory" in p for p in problems_of(text, base_dir=inside)
        )

    def test_symlink_out_of_the_directory(self, tmp_path: Path) -> None:
        inside = tmp_path / "scenarios"
        inside.mkdir()
        (tmp_path / "secret.yaml").write_text("x")
        (inside / "sequential.yaml").symlink_to(tmp_path / "secret.yaml")
        assert any(
            "inside the scenario's directory" in p for p in problems_of(SEQUENTIAL, base_dir=inside)
        )

    def test_directory_is_not_a_blueprint(self, tmp_path: Path) -> None:
        (tmp_path / "sequential.yaml").mkdir()
        assert any("no such file" in p for p in problems_of(SEQUENTIAL, base_dir=tmp_path))

    def test_text_without_base_dir_skips_the_file(self) -> None:
        loaded = load_scenario_text(SEQUENTIAL)
        assert loaded.blueprint_path is None and loaded.blueprint_digest is None


class TestFiles:
    def test_yaml_file(self, tmp_path: Path) -> None:
        (tmp_path / "sequential.yaml").write_text("name: x\n")
        path = tmp_path / "scenario.yaml"
        path.write_text(SEQUENTIAL)
        loaded = load_scenario(path)
        assert loaded.source == path and loaded.blueprint_path is not None

    def test_json_file(self, tmp_path: Path) -> None:
        (tmp_path / "sequential.yaml").write_text("name: x\n")
        data = load_scenario_text(SEQUENTIAL).scenario.model_dump(mode="json", by_alias=True)
        path = tmp_path / "scenario.json"
        path.write_text(json.dumps(data))
        assert load_scenario(path).scenario == load_scenario_text(SEQUENTIAL).scenario

    def test_missing_and_binary_files(self, tmp_path: Path) -> None:
        with pytest.raises(ScenarioError, match="cannot read"):
            load_scenario(tmp_path / "nope.yaml")
        binary = tmp_path / "bin.yaml"
        binary.write_bytes(b"\xff\xfe\x00")
        with pytest.raises(ScenarioError, match="cannot read"):
            load_scenario(binary)

    def test_oversized_file(self, tmp_path: Path) -> None:
        big = tmp_path / "big.yaml"
        big.write_text("a: " + "x" * MAX_SCENARIO_BYTES)
        with pytest.raises(ScenarioError, match="larger than"):
            load_scenario(big)

    def test_the_error_names_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.yaml"
        path.write_text("mode: nope\n")
        with pytest.raises(ScenarioError) as caught:
            load_scenario(path)
        assert str(path) in str(caught.value)
        assert caught.value.problems
