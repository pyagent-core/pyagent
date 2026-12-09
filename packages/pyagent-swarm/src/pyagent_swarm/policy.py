"""Policy engine and budget ledger for PyAgent Swarm (component A).

Implements plan section 8 (budget): a run's root limits are the single
source of truth, and every child reservation draws on them. The
invariant is ``settled + reserved <= root`` for both tokens and cost;
it is checked on every mutation, so a budget can never be silently
overspent.

Imports only :mod:`pyagent_swarm.contracts` and the standard library.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    BudgetError,
    ChildLimits,
    RunLimits,
    Task,
)

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    "AllocationLedger",
    "PolicyEngine",
    "RegistrationChecker",
    "Reservation",
]


class RegistrationChecker(Protocol):
    """What the policy engine needs from a registry (plan §9).

    A registry answers one question: is there a live, ready
    registration for this definition digest in this tenant? The
    policy engine does not import the registry module — any object
    with this method (the Phase 2 :class:`Registry` included)
    satisfies the protocol.
    """

    def has_live_registration(
        self,
        definition_digest: str,
        tenant: str,
        now: datetime | None = None,
    ) -> bool: ...


@dataclass
class Reservation:
    """Tokens/cost held for one task until it settles or is released."""

    task_id: str
    tokens: int
    cost_minor: int


class AllocationLedger:
    """Tracks settled usage and open reservations against root limits.

    ``settled_*`` counts usage that has actually happened;
    ``reservations`` holds usage promised to in-flight tasks. The two
    together must never exceed the run's root limits.
    """

    def __init__(self, run_id: str, limits: RunLimits) -> None:
        self.run_id = run_id
        self.limits = limits
        # Spawns, completions and cancellations all touch the ledger from
        # different threads.
        self._lock = threading.RLock()
        self.settled_tokens: int = 0
        self.settled_cost_minor: int = 0
        self.reservations: dict[str, Reservation] = {}
        self.descendant_count: int = 0
        self.active_executions: int = 0

    # -- totals ---------------------------------------------------------

    def reserved_tokens(self) -> int:
        with self._lock:
            return sum(r.tokens for r in self.reservations.values())

    def reserved_cost_minor(self) -> int:
        with self._lock:
            return sum(r.cost_minor for r in self.reservations.values())

    def total_tokens(self) -> int:
        """Settled + reserved tokens."""
        return self.settled_tokens + self.reserved_tokens()

    def total_cost_minor(self) -> int:
        """Settled + reserved cost (minor currency units)."""
        return self.settled_cost_minor + self.reserved_cost_minor()

    def remaining_tokens(self) -> int:
        return self.limits.total_tokens - self.total_tokens()

    def remaining_cost_minor(self) -> int:
        return self.limits.total_cost_minor - self.total_cost_minor()

    # -- counts ---------------------------------------------------------

    def count_descendants(self) -> int:
        return self.descendant_count

    def count_active_executions(self) -> int:
        return self.active_executions

    def count_reservations(self) -> int:
        return len(self.reservations)

    def record_descendant(self) -> int:
        """Record one new descendant; returns the new descendant count."""
        with self._lock:
            self.descendant_count += 1
            return self.descendant_count

    def increment_active_executions(self) -> int:
        with self._lock:
            self.active_executions += 1
            return self.active_executions

    def decrement_active_executions(self) -> int:
        with self._lock:
            self.active_executions = max(0, self.active_executions - 1)
            return self.active_executions

    def restore(
        self,
        settled_tokens: int,
        settled_cost_minor: int,
        holds: list[Reservation],
        descendants: int,
    ) -> None:
        """Reload totals recorded before a restart.

        Not an admission: spend that already happened is accepted even
        past the root limits, and :meth:`reserve` refuses from then on.
        """
        with self._lock:
            self.settled_tokens = settled_tokens
            self.settled_cost_minor = settled_cost_minor
            self.reservations = {hold.task_id: hold for hold in holds}
            self.descendant_count = descendants

    # -- invariant ------------------------------------------------------

    def check_invariant(self) -> None:
        """Raise :class:`BudgetError` if settled + reserved exceeds root."""
        if self.total_tokens() > self.limits.total_tokens:
            raise BudgetError(
                f"token budget exceeded: settled+reserved "
                f"{self.total_tokens()} > root {self.limits.total_tokens}"
            )
        if self.total_cost_minor() > self.limits.total_cost_minor:
            raise BudgetError(
                f"cost budget exceeded: settled+reserved "
                f"{self.total_cost_minor()} > root {self.limits.total_cost_minor}"
            )

    # -- reservations ---------------------------------------------------

    def reserve(self, task_id: str, tokens: int, cost_minor: int) -> Reservation:
        """Hold budget for ``task_id``; raises :class:`BudgetError`.

        Raises on a duplicate reservation for the same task, on
        non-positive amounts, or when the hold would break the
        invariant.
        """
        with self._lock:
            return self._reserve(task_id, tokens, cost_minor)

    def _reserve(self, task_id: str, tokens: int, cost_minor: int) -> Reservation:
        if task_id in self.reservations:
            raise BudgetError(f"task {task_id} already has a reservation")
        if tokens < 0 or cost_minor < 0:
            raise BudgetError("reservation amounts must not be negative")
        if self.total_tokens() + tokens > self.limits.total_tokens:
            raise BudgetError(
                f"token budget exceeded: reserving {tokens} for {task_id} "
                f"would reach {self.total_tokens() + tokens} "
                f"> root {self.limits.total_tokens}"
            )
        if self.total_cost_minor() + cost_minor > self.limits.total_cost_minor:
            raise BudgetError(
                f"cost budget exceeded: reserving {cost_minor} for {task_id} "
                f"would reach {self.total_cost_minor() + cost_minor} "
                f"> root {self.limits.total_cost_minor}"
            )
        reservation = Reservation(task_id=task_id, tokens=tokens, cost_minor=cost_minor)
        self.reservations[task_id] = reservation
        return reservation

    def settle(self, task_id: str, actual_tokens: int, actual_cost_minor: int) -> None:
        """Move a task's reservation to settled with its actual usage.

        The reservation is removed (its hold is freed) and the actual
        amounts are added to the settled totals. Settling a task with
        no reservation just adds the actuals. Spend that already
        happened is always recorded; if it used more than was held and
        took the run past its root limits, :class:`BudgetError` is
        raised after recording, and :meth:`reserve` refuses from then on.
        """
        if actual_tokens < 0 or actual_cost_minor < 0:
            raise BudgetError("settled amounts must not be negative")
        with self._lock:
            self._settle(task_id, actual_tokens, actual_cost_minor)

    def _settle(self, task_id: str, actual_tokens: int, actual_cost_minor: int) -> None:
        held = self.reservations.pop(task_id, None)
        self.settled_tokens += actual_tokens
        self.settled_cost_minor += actual_cost_minor
        held_tokens = held.tokens if held else 0
        held_cost = held.cost_minor if held else 0
        # A task that stayed inside its hold is not blamed for another's overspend.
        if actual_tokens > held_tokens or actual_cost_minor > held_cost:
            self.check_invariant()

    def release(self, task_id: str) -> None:
        """Drop a task's reservation without settling it.

        No-op when the task has no reservation.
        """
        with self._lock:
            self.reservations.pop(task_id, None)


class PolicyEngine:
    """Admission policy for spawning children (plan §8).

    Every check here is a refusal, never a silent cap: callers get an
    :class:`AdmissionError` (or :class:`BudgetError`) naming the rule
    that failed, so the parent can decide what to do instead.

    When a ``registry`` is supplied, admission also requires a live,
    ready registration for the child's definition digest in the
    parent's tenant (plan §9: delegation only to registered agents).
    Without a registry the check is skipped, preserving the Phase 1
    behaviour for runtimes that have not wired a registry in yet.
    """

    def __init__(
        self,
        ledger: AllocationLedger,
        registry: RegistrationChecker | None = None,
    ) -> None:
        self.ledger = ledger
        self.registry = registry

    def admit(
        self,
        parent_task: Task | None,
        definition: AgentDefinition,
        child_limits: ChildLimits,
        depth: int,
        permissions: frozenset[str],
        parent_deadline_seconds: int | None = None,
    ) -> None:
        """Approve spawning a child, or raise.

        Checks, in order: depth against ``max_depth``, descendant
        count against ``max_descendants``, a positive child token
        budget, and the child deadline against the parent deadline.
        When a registry is configured, a live registration for the
        child's definition digest in the parent's tenant is also
        required — an unregistered definition cannot be spawned.
        ``parent_task`` and ``definition`` are accepted for signature
        stability and future checks (e.g. definition allow-listing);
        they do not affect the current verdict. ``permissions`` is the
        set the child would run with; it is recorded by the caller,
        not re-checked here — use :meth:`check_permissions` for that.
        """
        limits = self.ledger.limits
        if depth > limits.max_depth:
            raise AdmissionError(f"depth {depth} exceeds max_depth {limits.max_depth}")
        if self.ledger.descendant_count >= limits.max_descendants:
            raise AdmissionError(
                f"descendant count {self.ledger.descendant_count} "
                f"reaches max_descendants {limits.max_descendants}"
            )
        if child_limits.max_tokens <= 0:
            raise AdmissionError(
                f"child max_tokens must be positive, got {child_limits.max_tokens}"
            )
        if (
            child_limits.deadline_seconds is not None
            and parent_deadline_seconds is not None
            and child_limits.deadline_seconds > parent_deadline_seconds
        ):
            raise AdmissionError(
                f"child deadline {child_limits.deadline_seconds}s exceeds "
                f"parent deadline {parent_deadline_seconds}s"
            )
        if self.registry is not None:
            tenant = parent_task.tenant if parent_task is not None else ""
            if not self.registry.has_live_registration(definition.digest, tenant):
                raise AdmissionError(
                    f"no live registration for definition "
                    f"{definition.namespace}/{definition.name}@"
                    f"{definition.version} in tenant {tenant!r}; "
                    "register the agent before delegating to it"
                )

    @staticmethod
    def validate_child_limits(parent_limits: ChildLimits, child_limits: ChildLimits) -> ChildLimits:
        """Return ``child_limits`` capped to ``parent_limits``.

        Each numeric field is the min of parent and child; the
        deadline is the min when both are set, otherwise whichever
        side sets one (a child with no deadline inherits none, and a
        parent with no deadline imposes none).
        """
        deadline: int | None
        if parent_limits.deadline_seconds is not None and child_limits.deadline_seconds is not None:
            deadline = min(parent_limits.deadline_seconds, child_limits.deadline_seconds)
        elif child_limits.deadline_seconds is not None:
            deadline = child_limits.deadline_seconds
        else:
            deadline = parent_limits.deadline_seconds
        costs = [
            c for c in (parent_limits.max_cost_minor, child_limits.max_cost_minor) if c is not None
        ]
        return ChildLimits(
            max_cost_minor=min(costs) if costs else None,
            max_tokens=min(parent_limits.max_tokens, child_limits.max_tokens),
            max_tool_calls=min(parent_limits.max_tool_calls, child_limits.max_tool_calls),
            max_messages=min(parent_limits.max_messages, child_limits.max_messages),
            max_attempts=min(parent_limits.max_attempts, child_limits.max_attempts),
            deadline_seconds=deadline,
        )

    @staticmethod
    def check_permissions(requested: frozenset[str], granted: frozenset[str]) -> None:
        """Raise :class:`AdmissionError` unless ``requested ⊆ granted``."""
        missing = requested - granted
        if missing:
            raise AdmissionError(f"requested permissions not granted: {sorted(missing)}")
