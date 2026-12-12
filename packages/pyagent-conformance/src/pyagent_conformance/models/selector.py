"""Event selectors: how a scenario names events without knowing their ids."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyagent_conformance.models.control import EventKind
from pyagent_conformance.models.evidence import EvidenceCategory

if TYPE_CHECKING:
    from pyagent_conformance.models.control import ControlEvent

_AGENT_PHASES = {
    "started": EventKind.AGENT_STARTED,
    "completed": EventKind.AGENT_COMPLETED,
    "failed": EventKind.AGENT_FAILED,
}

CATEGORY_OF_KIND: dict[EventKind, EvidenceCategory] = {
    **dict.fromkeys(
        (
            EventKind.RUN_STARTED,
            EventKind.RUN_COMPLETED,
            EventKind.RUN_FAILED,
            EventKind.RUN_CANCELLED,
        ),
        EvidenceCategory.LIFECYCLE,
    ),
    **dict.fromkeys(
        (EventKind.WORKFLOW_STARTED, EventKind.WORKFLOW_COMPLETED), EvidenceCategory.INTENT
    ),
    **dict.fromkeys(
        (EventKind.AGENT_STARTED, EventKind.AGENT_COMPLETED, EventKind.AGENT_FAILED),
        EvidenceCategory.AGENTS,
    ),
    **dict.fromkeys(
        (EventKind.ACTION_REQUESTED, EventKind.ACTION_AUTHORIZED, EventKind.ACTION_DENIED),
        EvidenceCategory.AUTHORITY,
    ),
    **dict.fromkeys(
        (
            EventKind.EFFECT_PREPARED,
            EventKind.EFFECT_COMMITTED,
            EventKind.EFFECT_ACKNOWLEDGED,
            EventKind.EFFECT_REPLAYED,
        ),
        EvidenceCategory.EFFECTS,
    ),
    **dict.fromkeys(
        (
            EventKind.RETRY_SCHEDULED,
            EventKind.CHECKPOINT_SAVED,
            EventKind.RESUME_STARTED,
            EventKind.FAULT_INJECTED,
        ),
        EvidenceCategory.RECOVERY,
    ),
}


@dataclass(frozen=True)
class EventSelector:
    """Matches events of one kind, optionally only those of one actor."""

    kind: EventKind
    actor_id: str | None = None

    @property
    def category(self) -> EvidenceCategory:
        return CATEGORY_OF_KIND[self.kind]

    def matches(self, event: ControlEvent) -> bool:
        if event.kind is not self.kind:
            return False
        return self.actor_id is None or (
            event.actor is not None and event.actor.actor_id == self.actor_id
        )

    def __str__(self) -> str:
        if self.actor_id is None:
            return self.kind.value
        return f"agent:{self.actor_id}:{self.kind.value.removeprefix('agent.')}"


def parse_selector(text: str) -> EventSelector:
    """Parse ``effect.committed`` or ``agent:<name>:<started|completed|failed>``."""
    if text.startswith("agent:"):
        name, _, phase = text.removeprefix("agent:").rpartition(":")
        if not name or phase not in _AGENT_PHASES:
            raise ValueError(
                f"bad agent selector {text!r}; use agent:<name>:started|completed|failed"
            )
        return EventSelector(_AGENT_PHASES[phase], name)
    try:
        return EventSelector(EventKind(text))
    except ValueError:
        raise ValueError(
            f"unknown event selector {text!r}; use an event kind such as "
            "'effect.committed' or agent:<name>:started|completed|failed"
        ) from None
