"""Isolated child context for PyAgent Swarm (component B).

Implements plan section 12 (context, artifacts, and memory): children
get isolated context by default — the task, selected evidence, relevant
constraints, and permitted artifact references — never the parent's full
history unless inheritance is explicit. Every item records its source,
sensitivity, and provenance, and peer / retrieved / tool content is
treated as data from an identified trust boundary.

This module builds on the concepts of PyAgent's context facilities
(``ContextLedger``, sensitivity, and trust levels) but does not import
``pyagent-context`` — that package is not installed on this VM — so the
types here are standalone and stdlib-only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .contracts import Task

__all__ = [
    "ChildContext",
    "ContextItem",
    "Obligations",
    "Sensitivity",
    "TrustLevel",
    "build_child_context",
    "redact",
    "summarize_result",
]

# Sensitivity order, least to most restrictive (plan section 12).
_SENSITIVITY_ORDER = ("public", "internal", "sensitive", "restricted")


class TrustLevel(StrEnum):
    """How much the Swarm trusts the source of a piece of context."""

    UNTRUSTED = "untrusted"
    PEER = "peer"
    TRUSTED = "trusted"
    SYSTEM = "system"


class Sensitivity(StrEnum):
    """Visibility classification of a piece of context.

    Ordered PUBLIC < INTERNAL < SENSITIVE < RESTRICTED; see
    :func:`redact` for the comparison used at the trust boundary.
    """

    PUBLIC = "public"
    INTERNAL = "internal"
    SENSITIVE = "sensitive"
    RESTRICTED = "restricted"


def _sensitivity_rank(level: Sensitivity) -> int:
    return _SENSITIVITY_ORDER.index(level.value)


@dataclass
class ContextItem:
    """One piece of evidence or retrieved content, with provenance."""

    content: str
    source: str
    sensitivity: Sensitivity = Sensitivity.PUBLIC
    trust: TrustLevel = TrustLevel.UNTRUSTED
    provenance: dict = field(default_factory=dict)


@dataclass
class ChildContext:
    """The isolated context handed to one child task (plan section 12)."""

    task_id: str
    tenant: str
    task_input: dict = field(default_factory=dict)
    evidence: list[ContextItem] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    sensitivity: Sensitivity = Sensitivity.PUBLIC
    provenance: dict = field(default_factory=dict)


@dataclass
class Obligations:
    """What a child still owes, kept outside compressed history (section 12).

    Task handles, permissions, pending messages, budgets, and
    obligations live outside compressed model history, so context
    compression cannot remove pending task obligations.
    """

    task_id: str
    handles: list[str] = field(default_factory=list)
    permissions: frozenset[str] = frozenset()
    pending_messages: int = 0
    budget_tokens_remaining: int = 0


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def build_child_context(
    parent_context: ChildContext | None,
    task: Task,
    task_input: dict,
    selected_evidence: list[ContextItem] | None = None,
    constraints: list[str] | None = None,
    artifact_refs: list[str] | None = None,
    inherit_full_history: bool = False,
) -> ChildContext:
    """Build the isolated context for a child task.

    Isolated by default: ``evidence`` is exactly the selected evidence,
    even when a parent context exists. Parent evidence is copied only
    when ``inherit_full_history`` is True, and then only the parent's
    evidence (selected evidence is appended after it, without
    duplicating an item already present). The same rule applies to
    constraints and artifact references. Provenance always records the
    parent task id (or ``None`` for a root) and whether full history
    was inherited, so the inheritance decision is auditable.
    """
    selected = list(selected_evidence) if selected_evidence else []
    if inherit_full_history and parent_context is not None:
        evidence = list(parent_context.evidence)
        seen = {(item.content, item.source) for item in evidence}
        for item in selected:
            if (item.content, item.source) not in seen:
                evidence.append(item)
                seen.add((item.content, item.source))
        merged_constraints = _dedupe_preserve_order(
            list(parent_context.constraints) + list(constraints or [])
        )
        merged_refs = _dedupe_preserve_order(
            list(parent_context.artifact_refs) + list(artifact_refs or [])
        )
    else:
        evidence = selected
        merged_constraints = list(constraints or [])
        merged_refs = list(artifact_refs or [])

    if evidence:
        sensitivity = max(
            (item.sensitivity for item in evidence),
            key=_sensitivity_rank,
        )
    else:
        sensitivity = Sensitivity.PUBLIC

    return ChildContext(
        task_id=task.id,
        tenant=task.tenant,
        task_input=dict(task_input),
        evidence=evidence,
        constraints=merged_constraints,
        artifact_refs=merged_refs,
        sensitivity=sensitivity,
        provenance={
            "parent_task_id": (
                parent_context.task_id if parent_context is not None else None
            ),
            "inherit_full_history": bool(inherit_full_history),
        },
    )


def redact(
    item: ContextItem, allowed_sensitivity: Sensitivity
) -> ContextItem | None:
    """Return ``item`` when it may cross a boundary, else ``None``.

    An item is allowed when its sensitivity does not outrank
    ``allowed_sensitivity`` under PUBLIC < INTERNAL < SENSITIVE <
    RESTRICTED. An item more sensitive than the boundary allows is
    dropped (``None``), never downgraded in place.
    """
    if _sensitivity_rank(item.sensitivity) > _sensitivity_rank(
        allowed_sensitivity
    ):
        return None
    return item


def summarize_result(output: dict, max_chars: int = 500) -> dict:
    """Compact summary plus references for a child result (plan section 12).

    Child results include a compact summary plus references to detailed
    evidence, rather than the full output. The summary is taken from
    ``output["summary"]`` when present, else ``output["text"]``, else a
    string ``output["result"]``, else the canonical JSON of the whole
    output; it is truncated to at most ``max_chars`` characters.
    ``sources`` is ``output.get("sources", [])``.
    """
    if isinstance(output.get("summary"), str):
        summary = output["summary"]
    elif isinstance(output.get("text"), str):
        summary = output["text"]
    elif isinstance(output.get("result"), str):
        summary = output["result"]
    else:
        import json

        summary = json.dumps(output, sort_keys=True, default=str)
    sources = output.get("sources", [])
    if not isinstance(sources, list):
        sources = [sources]
    return {"summary": summary[:max_chars], "sources": list(sources)}
