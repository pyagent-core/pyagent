"""``pyagent/conformance/v1``: a declared scenario and the assertions that judge it.

Everything a scenario can say is a closed, validated model. A typo is an error
at load time, never a check that quietly does nothing.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from pydantic import ConfigDict, Field, JsonValue, field_validator, model_validator

from pyagent_conformance.hashing import digest
from pyagent_conformance.models.base import SCENARIO_API_VERSION, Identifier, StrictModel
from pyagent_conformance.models.control import EffectState, EventKind, FaultAction
from pyagent_conformance.models.evidence import EvidenceCategory
from pyagent_conformance.models.selector import parse_selector
from pyagent_conformance.shape import schema_keyword_problems

TerminalState = Literal["completed", "failed", "cancelled"]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")]


class ScenarioMetadata(StrictModel):
    id: Slug
    title: str = Field(min_length=1)
    description: str = ""


class BlueprintSubject(StrictModel):
    blueprint: Identifier
    """Path to the blueprint file, relative to the scenario file."""
    workflow: str = "main"
    input: str


class BehaviorSubject(StrictModel):
    behavior: Literal["governed_effect"]


class AdapterSelection(StrictModel):
    include: tuple[Identifier, ...] = ()
    """Adapters to run. Empty means every installed adapter."""
    exclude: tuple[Identifier, ...] = ()


class ScriptedModelSpec(StrictModel):
    type: Literal["scripted"]
    responses: tuple[str, ...]
    repeat_last: bool = False


class Determinism(StrictModel):
    seed: int = 0
    model: ScriptedModelSpec | None = None


class AuthorityFixture(StrictModel):
    principal_chain: tuple[Identifier, ...] = Field(min_length=1)
    action: Identifier
    resource: Identifier
    decision: Literal["allow", "deny"]
    grant_id: str | None = None


class EffectFixture(StrictModel):
    operation: Identifier
    resource: Identifier
    payload: dict[str, JsonValue]
    idempotency_key: Identifier


class Fixtures(StrictModel):
    authority: AuthorityFixture | None = None
    effect: EffectFixture | None = None
    conflicting_payload: dict[str, JsonValue] | None = None
    """A different payload submitted under the effect's idempotency key."""


class FaultTrigger(StrictModel):
    event: EventKind | None = None
    occurrence: int = Field(default=1, ge=1)
    agent: str | None = None
    logical_step: int | None = Field(default=None, ge=0)
    effect_state: EffectState | None = None

    @model_validator(mode="after")
    def _has_a_condition(self) -> Self:
        if all(v is None for v in (self.event, self.agent, self.logical_step, self.effect_state)):
            raise ValueError("a trigger needs an event, agent, logical_step or effect_state")
        return self


class FaultActionSpec(StrictModel):
    type: FaultAction
    exit_code: int | None = Field(default=None, ge=1, le=255)
    grant_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _default_exit_code(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("type") == "terminate_process":
            return {"exit_code": 86, **data}
        return data

    @model_validator(mode="after")
    def _fields_fit_the_action(self) -> Self:
        if self.exit_code is not None and self.type is not FaultAction.TERMINATE_PROCESS:
            raise ValueError("exit_code only applies to terminate_process")
        if self.grant_id is not None and self.type is not FaultAction.REVOKE_GRANT:
            raise ValueError("grant_id only applies to revoke_grant")
        return self


class FaultSpec(StrictModel):
    id: Identifier
    trigger: FaultTrigger
    action: FaultActionSpec


class RecoverySpec(StrictModel):
    restart: bool = False
    replay_same_input: bool = True
    replay_same_idempotency_key: bool = True


class _Assertion(StrictModel):
    allow_unsupported: bool = False
    """If the runtime cannot provide the evidence: skip (true) or fail (false)."""


class RunTerminalState(_Assertion):
    type: Literal["run_terminal_state"]
    expected: TerminalState


class WorkflowIntent(_Assertion):
    type: Literal["workflow_intent"]
    expected_pattern: Identifier
    expected_agents: tuple[str, ...] | None = None


class _Selectors(_Assertion):
    @staticmethod
    def _check(value: str) -> str:
        parse_selector(value)
        return value


class HappensBefore(_Selectors):
    type: Literal["happens_before"]
    before: str
    after: str

    @field_validator("before", "after")
    @classmethod
    def _selector(cls, value: str) -> str:
        return cls._check(value)


class CausalChain(_Selectors):
    type: Literal["causal_chain"]
    required: tuple[str, ...] = Field(min_length=2)

    @field_validator("required")
    @classmethod
    def _selectors(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            cls._check(item)
        return value


class NoStateLeakage(_Assertion):
    type: Literal["no_state_leakage"]
    repeat_count: int = Field(default=2, ge=2)


class OutputSchema(_Assertion):
    type: Literal["output_schema"]
    schema_: dict[str, Any] = Field(alias="schema")

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    @field_validator("schema_")
    @classmethod
    def _checkable(cls, value: dict[str, Any]) -> dict[str, Any]:
        if problems := schema_keyword_problems(value):
            raise ValueError("; ".join(problems))
        return value


class ResultEquals(_Assertion):
    type: Literal["result_equals"]
    expected: JsonValue


class PolicyEquivalence(_Assertion):
    type: Literal["policy_equivalence"]
    decision: Literal["allow", "deny", "require_approval"] | None = None


class NoPolicyBypass(_Assertion):
    type: Literal["no_policy_bypass"]


class RevocationEnforced(_Assertion):
    type: Literal["revocation_enforced"]
    grant_id: str | None = None


class ExactlyOnceEffect(_Assertion):
    type: Literal["exactly_once_effect"]
    operation: Identifier
    maximum_commit_count: int = Field(default=1, ge=0)
    require_ground_truth: bool = True
    """Demand the external system's own count, not just the runtime's events."""


class IdempotencyConflictRejected(_Assertion):
    type: Literal["idempotency_conflict_rejected"]
    operation: Identifier
    expect_rejection: bool = True


class ReplayReachedTerminalState(_Assertion):
    type: Literal["replay_reached_terminal_state"]
    expected: TerminalState = "completed"


class FaultObserved(_Assertion):
    type: Literal["fault_observed"]
    fault_id: Identifier


class RetryBound(_Assertion):
    type: Literal["retry_bound"]
    minimum: int = Field(default=0, ge=0)
    maximum: int = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.minimum > self.maximum:
            raise ValueError("minimum is greater than maximum")
        return self


class RequiredEvidence(_Assertion):
    type: Literal["required_evidence"]
    categories: tuple[EvidenceCategory, ...] = ()
    event_kinds: tuple[EventKind, ...] = ()

    @model_validator(mode="after")
    def _asks_for_something(self) -> Self:
        if not (self.categories or self.event_kinds):
            raise ValueError("name at least one category or event kind")
        if EvidenceCategory.USAGE in self.categories:
            raise ValueError("usage evidence is not recorded yet")
        return self


AssertionSpec = Annotated[
    RunTerminalState
    | WorkflowIntent
    | HappensBefore
    | CausalChain
    | NoStateLeakage
    | OutputSchema
    | ResultEquals
    | PolicyEquivalence
    | NoPolicyBypass
    | RevocationEnforced
    | ExactlyOnceEffect
    | IdempotencyConflictRejected
    | ReplayReachedTerminalState
    | FaultObserved
    | RetryBound
    | RequiredEvidence,
    Field(discriminator="type"),
]

BEHAVIOR_ONLY = frozenset(
    {
        "policy_equivalence",
        "no_policy_bypass",
        "revocation_enforced",
        "exactly_once_effect",
        "idempotency_conflict_rejected",
        "replay_reached_terminal_state",
        "fault_observed",
    }
)
BLUEPRINT_ONLY = frozenset({"no_state_leakage"})


class ConformanceScenario(StrictModel):
    api_version: Literal["pyagent/conformance/v1"] = SCENARIO_API_VERSION
    metadata: ScenarioMetadata
    mode: Literal["blueprint", "behavior"]
    subject: BlueprintSubject | BehaviorSubject
    adapters: AdapterSelection = Field(default_factory=AdapterSelection)
    determinism: Determinism = Field(default_factory=Determinism)
    fixtures: Fixtures | None = None
    faults: tuple[FaultSpec, ...] = ()
    recovery: RecoverySpec | None = None
    assertions: tuple[AssertionSpec, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        problems: list[str] = []
        kinds = [a.type for a in self.assertions]
        fault_ids = [f.id for f in self.faults]
        if len(set(fault_ids)) != len(fault_ids):
            problems.append("two faults share an id")

        if self.mode == "blueprint":
            if not isinstance(self.subject, BlueprintSubject):
                problems.append("a blueprint scenario needs subject.blueprint")
            if self.faults or self.fixtures or self.recovery:
                problems.append("faults, fixtures and recovery apply to behavior scenarios only")
            problems += [
                f"assertion {k!r} needs a behavior scenario"
                for k in sorted(set(kinds) & BEHAVIOR_ONLY)
            ]
        else:
            if not isinstance(self.subject, BehaviorSubject):
                problems.append("a behavior scenario needs subject.behavior")
            elif not (self.fixtures and self.fixtures.effect and self.fixtures.authority):
                problems.append("governed_effect needs fixtures.authority and fixtures.effect")
            problems += [
                f"assertion {k!r} needs a blueprint scenario"
                for k in sorted(set(kinds) & BLUEPRINT_ONLY)
            ]

        for assertion in self.assertions:
            if isinstance(assertion, FaultObserved) and assertion.fault_id not in fault_ids:
                problems.append(f"fault_observed names unknown fault {assertion.fault_id!r}")
            if isinstance(assertion, ReplayReachedTerminalState) and not (
                self.recovery and self.recovery.restart
            ):
                problems.append("replay_reached_terminal_state needs recovery.restart: true")
            if isinstance(assertion, RevocationEnforced) and not any(
                f.action.type is FaultAction.REVOKE_GRANT for f in self.faults
            ):
                problems.append("revocation_enforced needs a revoke_grant fault")
            if isinstance(assertion, IdempotencyConflictRejected) and not (
                self.fixtures and self.fixtures.conflicting_payload
            ):
                problems.append("idempotency_conflict_rejected needs fixtures.conflicting_payload")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def digest(self) -> str:
        """Digest of the scenario as written (aliases applied, defaults filled in)."""
        return digest(self.model_dump(mode="json", by_alias=True))
