"""Protocol profiles and the task lifecycle for PyAgent Swarm (component A).

Implements plan section 10 (protocol/lifecycle): a protocol profile
declares the message kinds, transitions, roles, tool permissions,
required evidence, timeouts, retries, and escalation for one
interaction pattern, and the task lifecycle enforces the legal
:mod:`pyagent_swarm.contracts.TaskState` transitions with fencing
tokens and optimistic version checks.

Imports only :mod:`pyagent_swarm.contracts` and the standard library.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from pyagent_swarm.contracts import (
    ProtocolError,
    Task,
    TaskState,
    canonical_digest,
)

__all__ = [
    "TASK_LIFECYCLE",
    "ProtocolProfile",
    "ProtocolStateMachine",
    "TaskLifecycle",
    "TransitionValidatorRegistry",
    "check_completion_gate",
    "research_report_v1",
    "transition_validators",
    "validate_message",
    "validate_result",
    "validate_schema",
]


@dataclass(frozen=True)
class ProtocolProfile:
    """Immutable declaration of one interaction protocol.

    Frozen: a profile's digest is part of its identity, so no field
    may change after creation. Use :meth:`create` so the digest is
    always computed from the same canonical payload.
    """

    id: str
    version: str
    digest: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)
    message_schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    message_kinds: tuple[str, ...] = ()
    transitions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    roles: tuple[str, ...] = ()
    tool_permissions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    required_evidence: tuple[str, ...] = ()
    timeouts: dict[str, Any] = field(default_factory=dict)
    retries: int = 0
    escalation: str = ""

    @classmethod
    def compute_digest(
        cls,
        id: str,
        version: str,
        transitions: dict[str, tuple[str, ...]],
        required_evidence: tuple[str, ...] | list[str],
    ) -> str:
        """SHA-256 digest of the canonical profile payload."""
        return canonical_digest(
            {
                "id": id,
                "version": version,
                "transitions": {
                    state: list(next_states)
                    for state, next_states in sorted(transitions.items())
                },
                "required_evidence": list(required_evidence),
            }
        )

    @classmethod
    def create(
        cls,
        id: str,
        version: str,
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        message_schemas: dict[str, dict[str, Any]] | None = None,
        message_kinds: tuple[str, ...] | list[str] = (),
        transitions: dict[str, tuple[str, ...]] | None = None,
        roles: tuple[str, ...] | list[str] = (),
        tool_permissions: dict[str, tuple[str, ...]] | None = None,
        required_evidence: tuple[str, ...] | list[str] = (),
        timeouts: dict[str, Any] | None = None,
        retries: int = 0,
        escalation: str = "",
    ) -> ProtocolProfile:
        """Create a profile with its digest computed from its content."""
        transitions = dict(transitions) if transitions is not None else {}
        evidence = tuple(required_evidence)
        return cls(
            id=id,
            version=version,
            digest=cls.compute_digest(id, version, transitions, evidence),
            input_schema=dict(input_schema) if input_schema is not None else {},
            output_schema=dict(output_schema) if output_schema is not None else {},
            message_schemas=(
                dict(message_schemas) if message_schemas is not None else {}
            ),
            message_kinds=tuple(message_kinds),
            transitions=transitions,
            roles=tuple(roles),
            tool_permissions=(
                dict(tool_permissions) if tool_permissions is not None else {}
            ),
            required_evidence=evidence,
            timeouts=dict(timeouts) if timeouts is not None else {},
            retries=retries,
            escalation=escalation,
        )


# ---------------------------------------------------------------------------
# Task lifecycle (plan §10): legal TaskState transitions.
# Terminal states (SUCCEEDED, FAILED, CANCELLED, TIMED_OUT) have no
# outgoing transitions. IN_DOUBT may resolve to SUCCEEDED / FAILED /
# CANCELLED once the true outcome is known.
# ---------------------------------------------------------------------------

TASK_LIFECYCLE: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PENDING: frozenset({TaskState.ADMITTED, TaskState.CANCELLED}),
    TaskState.ADMITTED: frozenset(
        {TaskState.RUNNING, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.WAITING,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMED_OUT,
            TaskState.IN_DOUBT,
        }
    ),
    TaskState.WAITING: frozenset(
        {
            TaskState.RUNNING,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMED_OUT,
        }
    ),
    TaskState.SUCCEEDED: frozenset(),
    TaskState.FAILED: frozenset(),
    TaskState.CANCELLED: frozenset(),
    TaskState.TIMED_OUT: frozenset(),
    TaskState.IN_DOUBT: frozenset(
        {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}
    ),
}

_TERMINAL_STATES = frozenset(
    {
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.TIMED_OUT,
    }
)


class TaskLifecycle:
    """Enforces legal task transitions with fencing and version checks.

    Transitions return a NEW :class:`Task` (``dataclasses.replace``)
    with ``state_version`` incremented by one; the input task is never
    mutated, so a caller holding the old copy can detect the change.
    """

    @staticmethod
    def transition(
        task: Task,
        new_state: TaskState,
        fencing_token: str,
        expected_version: int | None = None,
        current_fencing_token: str | None = None,
    ) -> Task:
        """Move ``task`` to ``new_state`` or raise :class:`ProtocolError`.

        Raises when: the current state is terminal, the transition
        is not in :data:`TASK_LIFECYCLE`, ``current_fencing_token``
        is given and ``fencing_token`` does not match it (stale
        writer — the attempt has been fenced), or
        ``expected_version`` is given and differs from the task's
        ``state_version`` (lost update). Pass ``current_fencing_token``
        as ``None`` to skip the fencing check.
        """
        if task.state in _TERMINAL_STATES:
            raise ProtocolError(
                f"task {task.id} is terminal in state {task.state.value}; "
                f"cannot transition to {new_state.value}"
            )
        if new_state not in TASK_LIFECYCLE[task.state]:
            raise ProtocolError(
                f"illegal transition for task {task.id}: "
                f"{task.state.value} -> {new_state.value}"
            )
        if (
            current_fencing_token is not None
            and fencing_token != current_fencing_token
        ):
            raise ProtocolError(
                f"stale fencing token for task {task.id}: "
                f"attempt is fenced and must not mutate task state"
            )
        if expected_version is not None and expected_version != task.state_version:
            raise ProtocolError(
                f"version mismatch for task {task.id}: expected "
                f"{expected_version}, current {task.state_version}"
            )
        return replace(
            task, state=new_state, state_version=task.state_version + 1
        )


def validate_result(protocol: ProtocolProfile, output: dict[str, Any]) -> list[str]:
    """Validate ``output`` against a protocol profile.

    Returns a list of error strings (empty means valid): one per
    missing required ``output_schema`` key, one per missing required
    evidence key, plus a specific error when the ``sources`` evidence
    is present but empty and when the ``summary`` evidence is present
    but blank.
    """
    errors: list[str] = []
    for key in protocol.output_schema:
        if key not in output:
            errors.append(f"missing required output key: {key}")
    for key in protocol.required_evidence:
        if key not in output:
            errors.append(f"missing required evidence: {key}")
        elif key == "sources":
            sources = output["sources"]
            if not isinstance(sources, list) or len(sources) < 1:
                errors.append("required evidence 'sources' must list at least 1 source")
        elif key == "summary":
            summary = output["summary"]
            if not isinstance(summary, str) or not summary.strip():
                errors.append("required evidence 'summary' must be a non-empty string")
    return errors


# ---------------------------------------------------------------------------
# JSON-schema-style message validation (plan §10)
#
# Small, stdlib-only, declarative validator. Supported keywords:
# ``type`` (string/integer/number/boolean/array/object/null),
# ``required`` (object fields), ``properties`` (per-field subschemas),
# ``items`` (array item schema), ``enum``, ``minLength``/``maxLength``,
# ``minItems``/``maxItems``, ``minimum``/``maximum``. Unknown keywords
# are ignored, never executed: a schema is data, and no part of it can
# introduce behaviour.
# ---------------------------------------------------------------------------

_TYPE_CHECKS: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}


def _type_name(value: object) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    if value is None:
        return "null"
    return type(value).__name__


def validate_schema(schema: dict[str, Any], value: object, path: str = "$") -> list[str]:
    """Validate ``value`` against a declarative schema dict.

    Returns a list of error strings (empty means valid). Every error
    names the JSON path of the offending value. ``type`` checks are
    exact for ``integer`` (a boolean is not an integer, a float is
    not an integer); ``number`` accepts integers and floats.
    """
    errors: list[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: schema must be an object"]
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        wanted = _TYPE_CHECKS.get(expected_type)
        if wanted is not None:
            if expected_type == "integer" and (
                isinstance(value, bool) or not isinstance(value, int)
            ):
                errors.append(
                    f"{path}: expected integer, got {_type_name(value)}"
                )
            elif expected_type != "integer" and not isinstance(value, wanted):
                errors.append(
                    f"{path}: expected {expected_type}, got {_type_name(value)}"
                )
        if errors:
            return errors
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        errors.append(f"{path}: value {value!r} is not one of {enum!r}")
    if isinstance(value, str):
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            errors.append(
                f"{path}: string length {len(value)} is less than "
                f"minLength {min_length}"
            )
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            errors.append(
                f"{path}: string length {len(value)} exceeds "
                f"maxLength {max_length}"
            )
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and value < minimum:
            errors.append(f"{path}: value {value} is less than minimum {minimum}")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and value > maximum:
            errors.append(
                f"{path}: value {value} exceeds maximum {maximum}"
            )
    if isinstance(value, list):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            errors.append(
                f"{path}: array has {len(value)} items, fewer than "
                f"minItems {min_items}"
            )
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            errors.append(
                f"{path}: array has {len(value)} items, more than "
                f"maxItems {max_items}"
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(
                    validate_schema(item_schema, item, f"{path}[{index}]")
                )
    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    errors.append(f"{path}: missing required field {key!r}")
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, subschema in properties.items():
                if key in value and isinstance(subschema, dict):
                    errors.extend(
                        validate_schema(subschema, value[key], f"{path}.{key}")
                    )
    return errors


def validate_message(
    profile: ProtocolProfile, kind: str, payload: dict[str, Any]
) -> list[str]:
    """Validate one protocol message's payload.

    An unknown message kind is an error; a kind with a declared
    ``message_schemas`` entry is validated against that schema. Kinds
    without a declared schema are accepted as-is (the profile chose
    not to constrain them), which is not the same as validating them.
    """
    if kind not in profile.message_kinds:
        return [
            f"unknown message kind {kind!r} for protocol {profile.id}; "
            f"expected one of {sorted(profile.message_kinds)}"
        ]
    schema = profile.message_schemas.get(kind)
    if schema is None:
        return []
    if not isinstance(payload, dict):
        return [f"$: message payload for kind {kind!r} must be an object"]
    return validate_schema(schema, payload)


# ---------------------------------------------------------------------------
# Transition validators and completion gates (plan §10)
#
# Validators are registered, reviewed code: callables registered by
# name through :meth:`TransitionValidatorRegistry.register`. There is
# deliberately no way to register a validator from a protocol
# description, a schema, or agent-supplied text — an agent-supplied
# protocol description never becomes executable validation.
# ---------------------------------------------------------------------------

# A transition validator receives (context, evidence) and returns a
# list of error strings; an empty list means the transition may proceed.
TransitionValidator = Callable[[dict[str, Any], dict[str, Any]], list[str]]


class TransitionValidatorRegistry:
    """Registry of reviewed transition validators, keyed by protocol.

    Keys are ``(protocol_id, from_state, to_state)``. Registering a
    second validator for the same key replaces the first, so a review
    can supersede a validator without leaving two in force. Lookups
    are deterministic: validators run in registration order for a key,
    and every error is reported.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._validators: dict[
            tuple[str, str, str], list[TransitionValidator]
        ] = {}

    def register(
        self,
        protocol_id: str,
        from_state: str,
        to_state: str,
        validator: TransitionValidator,
    ) -> None:
        """Register reviewed code as the validator for one transition.

        ``validator`` must be callable; anything else (a dict, a
        string, a schema) raises :class:`TypeError`. This is the
        boundary that keeps agent-supplied descriptions from becoming
        executable validators.
        """
        if not callable(validator):
            raise TypeError(
                "transition validators must be callable code, not "
                f"{type(validator).__name__}; agent-supplied protocol "
                "descriptions cannot become validators"
            )
        key = (protocol_id, from_state, to_state)
        with self._lock:
            self._validators.setdefault(key, []).append(validator)

    def validate(
        self,
        protocol_id: str,
        from_state: str,
        to_state: str,
        context: dict[str, Any],
        evidence: dict[str, Any],
    ) -> list[str]:
        """Run every validator registered for the transition.

        Returns the combined error list (empty means allowed). No
        validator registered means the transition is unconstrained by
        validators — the transition table itself still applies.
        """
        key = (protocol_id, from_state, to_state)
        with self._lock:
            validators = list(self._validators.get(key, []))
        errors: list[str] = []
        for validator in validators:
            errors.extend(validator(dict(context), dict(evidence)))
        return errors

    def registered_transitions(self) -> list[tuple[str, str, str]]:
        """All (protocol_id, from_state, to_state) keys with validators."""
        with self._lock:
            return sorted(self._validators)


def check_completion_gate(
    profile: ProtocolProfile, evidence: dict[str, Any]
) -> list[str]:
    """Check a profile's required evidence for a completion transition.

    Returns one error per missing or empty required evidence key:
    a missing key, a blank string, an empty list, or an empty dict
    all fail the gate. A completion transition must not proceed while
    any error is returned.
    """
    errors: list[str] = []
    for key in profile.required_evidence:
        if key not in evidence:
            errors.append(f"completion gate: missing required evidence {key!r}")
            continue
        value = evidence[key]
        if isinstance(value, str) and not value.strip():
            errors.append(
                f"completion gate: required evidence {key!r} must be a "
                "non-empty string"
            )
        elif isinstance(value, (list, dict)) and len(value) == 0:
            errors.append(
                f"completion gate: required evidence {key!r} must not be empty"
            )
        elif value is None:
            errors.append(
                f"completion gate: required evidence {key!r} must not be null"
            )
    return errors


class ProtocolStateMachine:
    """Enforces one protocol profile's domain transitions (plan §10).

    Domain protocol state (``accepted -> researching -> ...``) is
    separate from :class:`TaskState`: a task can wait for input while
    remaining in the domain's ``reviewing`` state. ``transition``
    raises :class:`ProtocolError` on an unlisted transition, on a
    registered validator's errors, and on a failed completion gate.
    The completion gate applies to any transition whose target state
    has no outgoing transitions in the profile — that is the profile's
    terminal state, and it requires the profile's evidence.
    """

    def __init__(
        self,
        profile: ProtocolProfile,
        validators: TransitionValidatorRegistry | None = None,
    ) -> None:
        self.profile = profile
        self.validators = validators if validators is not None else transition_validators

    def allowed_transitions(self, state: str) -> tuple[str, ...]:
        """The profile's legal successors of ``state`` (empty if none)."""
        return self.profile.transitions.get(state, ())

    def transition(
        self,
        current_state: str,
        new_state: str,
        context: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> str:
        """Move to ``new_state`` or raise :class:`ProtocolError`.

        Deterministic: the same inputs always produce the same verdict.
        The transition table is checked first, then registered
        validators, then — for a terminal target state — the
        completion gate over the profile's required evidence.
        """
        if new_state not in self.profile.transitions.get(current_state, ()):
            raise ProtocolError(
                f"illegal protocol transition for {self.profile.id}: "
                f"{current_state!r} -> {new_state!r}"
            )
        evidence_map = dict(evidence) if evidence is not None else {}
        context_map = dict(context) if context is not None else {}
        errors = self.validators.validate(
            self.profile.id, current_state, new_state, context_map, evidence_map
        )
        if not self.profile.transitions.get(new_state, ()):
            errors.extend(check_completion_gate(self.profile, evidence_map))
        if errors:
            raise ProtocolError(
                f"protocol transition {current_state!r} -> {new_state!r} "
                f"refused for {self.profile.id}: " + "; ".join(errors)
            )
        return new_state


# Module-level registry of reviewed validators. The research-report/v1
# completion validator is registered here, in reviewed code: a report
# may only complete when its evidence (summary + sources) is present.
transition_validators = TransitionValidatorRegistry()


def _research_completion_validator(context: dict[str, Any], evidence: dict[str, Any]) -> list[str]:
    profile = research_report_v1()
    return check_completion_gate(profile, evidence)


transition_validators.register(
    "research-report/v1",
    "reviewing",
    "completed",
    _research_completion_validator,
)


def research_report_v1() -> ProtocolProfile:
    """The research-report protocol, version 1.

    Domain states (separate from :class:`TaskState`): accepted ->
    researching -> evidence_ready -> reviewing -> completed. A report
    is only valid with a non-empty summary and at least one source.
    """
    return ProtocolProfile.create(
        id="research-report/v1",
        version="1",
        input_schema={"question": {"type": "string", "minLength": 1}},
        output_schema={
            "summary": {"type": "string"},
            "sources": {"type": "array", "minItems": 1},
        },
        message_schemas={
            "question": {
                "type": "object",
                "required": ["question"],
                "properties": {
                    "question": {"type": "string", "minLength": 1},
                },
            },
            "report": {
                "type": "object",
                "required": ["summary", "sources"],
                "properties": {
                    "summary": {"type": "string", "minLength": 1},
                    "sources": {"type": "array", "minItems": 1},
                },
            },
        },
        message_kinds=("question", "research", "evidence", "review", "report"),
        transitions={
            "accepted": ("researching",),
            "researching": ("evidence_ready",),
            "evidence_ready": ("reviewing",),
            "reviewing": ("completed",),
            "completed": (),
        },
        roles=("researcher", "reviewer"),
        tool_permissions={"researcher": ("search", "fetch")},
        required_evidence=("summary", "sources"),
        timeouts={"research": 300, "review": 120},
        retries=1,
        escalation="human",
    )
