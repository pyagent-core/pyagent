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

from dataclasses import dataclass, field, replace

from pyagent_swarm.contracts import (
    ProtocolError,
    Task,
    TaskState,
    canonical_digest,
)

__all__ = [
    "TASK_LIFECYCLE",
    "ProtocolProfile",
    "TaskLifecycle",
    "research_report_v1",
    "validate_result",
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
    input_schema: dict = field(default_factory=dict)
    output_schema: dict = field(default_factory=dict)
    message_kinds: tuple[str, ...] = ()
    transitions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    roles: tuple[str, ...] = ()
    tool_permissions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    required_evidence: tuple[str, ...] = ()
    timeouts: dict = field(default_factory=dict)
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
        input_schema: dict | None = None,
        output_schema: dict | None = None,
        message_kinds: tuple[str, ...] | list[str] = (),
        transitions: dict[str, tuple[str, ...]] | None = None,
        roles: tuple[str, ...] | list[str] = (),
        tool_permissions: dict[str, tuple[str, ...]] | None = None,
        required_evidence: tuple[str, ...] | list[str] = (),
        timeouts: dict | None = None,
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


def validate_result(protocol: ProtocolProfile, output: dict) -> list[str]:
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
