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

import threading
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pyagent_swarm.contracts import new_id, utcnow

if TYPE_CHECKING:
    from datetime import datetime

    from .contracts import Task

__all__ = [
    "ArtifactRef",
    "ChildContext",
    "CompressedContext",
    "ContextItem",
    "Obligation",
    "ObligationRegistry",
    "Obligations",
    "Sensitivity",
    "TrustLevel",
    "build_child_context",
    "check_artifact_access",
    "compress_context",
    "redact",
    "summarize_result",
    "verify_preserved",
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
    provenance: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChildContext:
    """The isolated context handed to one child task (plan section 12)."""

    task_id: str
    tenant: str
    task_input: dict[str, Any] = field(default_factory=dict)
    evidence: list[ContextItem] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    artifacts: list[ArtifactRef] = field(default_factory=list)
    sensitivity: Sensitivity = Sensitivity.PUBLIC
    provenance: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ArtifactRef:
    """A reference to an artifact, with provenance and sensitivity.

    A reference is not the artifact's bytes: it carries the digest so
    the content can be verified on fetch, the owner tenant and access
    policy so :func:`check_artifact_access` can enforce the visibility
    boundary, and provenance (which task produced it, from what
    source) so a consumer can audit where it came from. References —
    unlike evidence content — survive context compression.
    """

    ref: str
    digest: str
    media_type: str = "application/octet-stream"
    size_bytes: int = 0
    owner_tenant: str = ""
    access_policy: str = "private"
    sensitivity: Sensitivity = Sensitivity.PUBLIC
    provenance: dict[str, Any] = field(default_factory=dict)


def check_artifact_access(ref: ArtifactRef, requester_tenant: str) -> bool:
    """True when ``requester_tenant`` may fetch ``ref``.

    The owner tenant always may. Any other tenant may only when the
    access policy is ``"shared"`` or ``"public"`` — a ``"private"``
    artifact never crosses a tenant boundary, whatever its
    sensitivity says.
    """
    if ref.owner_tenant == requester_tenant:
        return True
    return ref.access_policy in ("shared", "public")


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
    obligation_ids: list[str] = field(default_factory=list)


@dataclass
class Obligation:
    """One pending obligation owed by a task (plan §12).

    An obligation is a durable record, not model text: it lives in
    the :class:`ObligationRegistry`, outside any compressed model
    history. ``kind`` names what is owed (for example
    ``"complete-child"``, ``"deliver-result"``, ``"settle-usage"``);
    ``status`` is ``"pending"``, ``"fulfilled"``, or ``"cancelled"``.
    """

    id: str
    task_id: str
    kind: str
    description: str
    status: str = "pending"
    created_at: datetime = field(default_factory=utcnow)
    due: datetime | None = None


class ObligationRegistry:
    """Durable obligations, kept outside compressed model history.

    The registry is the authority on what a task still owes. Context
    compression reads from it but never writes to it, and never
    deletes from it: compressing a context cannot fulfil, cancel, or
    drop an obligation. Thread-safe under an ``RLock``.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._obligations: dict[str, Obligation] = {}

    def add(
        self,
        task_id: str,
        kind: str,
        description: str,
        due: datetime | None = None,
    ) -> Obligation:
        """Record a new pending obligation for ``task_id``."""
        obligation = Obligation(
            id=new_id("obl"),
            task_id=task_id,
            kind=kind,
            description=description,
            status="pending",
            created_at=utcnow(),
            due=due,
        )
        with self._lock:
            self._obligations[obligation.id] = obligation
        return obligation

    def get(self, obligation_id: str) -> Obligation | None:
        """The obligation, or ``None`` when unknown."""
        with self._lock:
            return self._obligations.get(obligation_id)

    def pending_for(self, task_id: str) -> list[Obligation]:
        """Pending obligations for ``task_id``, in creation order."""
        with self._lock:
            return [
                obligation
                for obligation in self._obligations.values()
                if obligation.task_id == task_id and obligation.status == "pending"
            ]

    def all_for(self, task_id: str) -> list[Obligation]:
        """Every obligation for ``task_id``, any status, in creation order."""
        with self._lock:
            return [
                obligation
                for obligation in self._obligations.values()
                if obligation.task_id == task_id
            ]

    def fulfill(self, obligation_id: str) -> Obligation:
        """Mark an obligation fulfilled; unknown ids raise ``KeyError``.

        Only a pending obligation may be fulfilled; fulfilling a
        fulfilled or cancelled one raises :class:`ValueError`, so a
        double fulfilment is a caller bug, not a silent no-op.
        """
        with self._lock:
            obligation = self._obligations.get(obligation_id)
            if obligation is None:
                raise KeyError(f"unknown obligation {obligation_id}")
            if obligation.status != "pending":
                raise ValueError(
                    f"obligation {obligation_id} is {obligation.status}, "
                    "not pending"
                )
            obligation.status = "fulfilled"
            return obligation

    def cancel(self, obligation_id: str, reason: str = "") -> Obligation:
        """Mark an obligation cancelled (``reason`` is recorded).

        Only a pending obligation may be cancelled.
        """
        with self._lock:
            obligation = self._obligations.get(obligation_id)
            if obligation is None:
                raise KeyError(f"unknown obligation {obligation_id}")
            if obligation.status != "pending":
                raise ValueError(
                    f"obligation {obligation_id} is {obligation.status}, "
                    "not pending"
                )
            obligation.status = "cancelled"
            if reason:
                obligation.description = f"{obligation.description} [cancelled: {reason}]"
            return obligation

    def obligations_for(self, task_id: str) -> Obligations:
        """The :class:`Obligations` snapshot for ``task_id``.

        The snapshot's ``obligation_ids`` are the pending obligation
        ids; handles, permissions, pending messages, and budgets are
        filled in by the caller (see :func:`compress_context`), which
        passes the live values through untouched.
        """
        return Obligations(
            task_id=task_id,
            obligation_ids=[o.id for o in self.pending_for(task_id)],
        )


@dataclass
class CompressedContext:
    """A context after model-history compression (plan §12).

    Only the evidence *content* is compressed: the summary is a
    truncated digest of the evidence, at most ``max_chars``
    characters. Everything the task still needs to act — its
    obligations, handles, permissions, pending messages, budget, and
    artifact references — is carried verbatim in fields compression
    never touches. :func:`verify_preserved` proves the carry-over.
    """

    task_id: str
    tenant: str
    summary: str
    obligations: Obligations
    artifact_refs: list[str] = field(default_factory=list)
    artifacts: list[ArtifactRef] = field(default_factory=list)
    sensitivity: Sensitivity = Sensitivity.PUBLIC
    provenance: dict[str, Any] = field(default_factory=dict)


def compress_context(
    context: ChildContext,
    obligations: Obligations,
    max_chars: int = 500,
) -> CompressedContext:
    """Compress a child context's evidence without losing obligations.

    The evidence items are reduced to a single summary string (each
    item contributes its content, truncated so the whole summary fits
    ``max_chars``); the ``obligations`` object — task handles,
    permissions, pending messages, budgets, and obligation ids — is
    carried by reference, unmodified. Artifact references are carried
    verbatim: they are references, not content, so compression has no
    reason to drop them. Nothing in this function can remove a
    pending obligation; that is the property :func:`verify_preserved`
    checks.
    """
    if max_chars < 0:
        raise ValueError("max_chars must not be negative")
    parts: list[str] = []
    remaining = max_chars
    for item in context.evidence:
        if remaining <= 0:
            break
        chunk = item.content[:remaining]
        parts.append(chunk)
        remaining -= len(chunk)
    summary = "".join(parts)
    return CompressedContext(
        task_id=context.task_id,
        tenant=context.tenant,
        summary=summary,
        obligations=obligations,
        artifact_refs=list(context.artifact_refs),
        artifacts=list(context.artifacts),
        sensitivity=context.sensitivity,
        provenance=dict(context.provenance),
    )


def verify_preserved(
    before: Obligations, compressed: CompressedContext
) -> list[str]:
    """Prove compression preserved every obligation-bearing field.

    Returns a list of discrepancies (empty means preserved): the
    task id, the full handle list, the permission set, the pending
    message count, the remaining budget, and every obligation id must
    be identical between the pre-compression snapshot and the
    compressed context. A non-empty return is a compression bug, not
    a warning.
    """
    after = compressed.obligations
    errors: list[str] = []
    if after.task_id != before.task_id:
        errors.append(
            f"task_id changed: {before.task_id!r} -> {after.task_id!r}"
        )
    if after.handles != before.handles:
        errors.append(
            f"handles changed: {before.handles!r} -> {after.handles!r}"
        )
    if after.permissions != before.permissions:
        errors.append(
            f"permissions changed: {sorted(before.permissions)!r} -> "
            f"{sorted(after.permissions)!r}"
        )
    if after.pending_messages != before.pending_messages:
        errors.append(
            "pending_messages changed: "
            f"{before.pending_messages} -> {after.pending_messages}"
        )
    if after.budget_tokens_remaining != before.budget_tokens_remaining:
        errors.append(
            "budget_tokens_remaining changed: "
            f"{before.budget_tokens_remaining} -> "
            f"{after.budget_tokens_remaining}"
        )
    if after.obligation_ids != before.obligation_ids:
        errors.append(
            f"obligation_ids changed: {before.obligation_ids!r} -> "
            f"{after.obligation_ids!r}"
        )
    if compressed.task_id != before.task_id:
        errors.append(
            f"compressed task_id {compressed.task_id!r} does not match "
            f"obligations task {before.task_id!r}"
        )
    return errors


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
    task_input: dict[str, Any],
    selected_evidence: list[ContextItem] | None = None,
    constraints: list[str] | None = None,
    artifact_refs: list[str] | None = None,
    artifacts: list[ArtifactRef] | None = None,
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
    selected_artifacts = list(artifacts) if artifacts else []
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
        merged_artifacts = list(parent_context.artifacts)
        seen_refs = {artifact.ref for artifact in merged_artifacts}
        for artifact in selected_artifacts:
            if artifact.ref not in seen_refs:
                merged_artifacts.append(artifact)
                seen_refs.add(artifact.ref)
    else:
        evidence = selected
        merged_constraints = list(constraints or [])
        merged_refs = list(artifact_refs or [])
        merged_artifacts = selected_artifacts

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
        artifacts=merged_artifacts,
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


def summarize_result(output: dict[str, Any], max_chars: int = 500) -> dict[str, Any]:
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
