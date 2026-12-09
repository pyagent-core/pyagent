"""Governed runtime for recursive agents (PyAgent Swarm, Phase 0-1).

Implements plan §7 (runtime API, spawn transaction, ownership/scheduling)
on top of the sibling components:

- ``contracts`` — Task/Run/TaskAttempt/TaskResult records and error types.
- ``policy`` — per-run PolicyEngine admission and AllocationLedger budget.
- ``protocols`` — TaskLifecycle transitions and research-report/v1 validation.
- ``messaging`` — EventBus fan-out and MailboxRouter delivery.
- ``context`` — isolated ChildContext construction for spawned agents.
- ``storage`` — RunStore persistence (in-memory by default, SQLite optional).
- ``backends`` — AgentBackend execution (NativeBackend, plus the real
  DeepAgentsBackend when the ``deepagents`` extra is installed).
- ``spec`` — SwarmPlan blueprints (``from_spec`` / ``from_blueprint``).

Design notes (see BUILD_NOTES.md for the full list):

- Every descendant goes through the single admission path
  :meth:`SwarmRuntime.spawn_child`: idempotency check, permission check,
  policy admission, ledger reservation, task commit, then dispatch to a
  worker thread. On any admission failure nothing is created and no
  reservation is held.
- Permissions: a child may only use tools its parent holds. The child's
  requested permissions are its definition's declared ``tools``; they
  must be a subset of the parent task's granted permissions (plan §8:
  "child permissions are subsets of the parent's delegable authority").
  A task's granted permissions are the tools of the definition it is
  executing with, plus the session authority (``spawn``/``send``/``wait``/
  ``cancel``). A bare root task — one no definition is executing yet —
  is the trusted host principal, so it is granted the tools of every
  registered definition. A child is granted its own tools plus the
  session authority, so it can never delegate a tool it does not hold.
- Each task runs on its own thread and holds one of
  ``max_active_executions`` slots while it executes. A task blocked in
  ``wait()`` lends its slot back, so nested spawn-and-wait cannot
  deadlock, even with a single slot.
- ``TaskLifecycle.transition`` returns a NEW Task; the runtime always
  rebinds to it and persists it, so the in-memory index and the store
  never hold a stale state.
- Event emission is best-effort telemetry: a failing EventBus must never
  fail a task. Authorization, protocol and allocation decisions are not
  telemetry and are never swallowed.
- Phase 1 is local-only: ``SwarmSession.delegate`` resolves local
  registrations only; remote delegation raises :class:`AdmissionError`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import threading
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, Future
from concurrent.futures import wait as _futures_wait
from dataclasses import fields as _dataclass_fields
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pyagent_swarm.backends.native import MockModelDriver, NativeBackend
from pyagent_swarm.context import ChildContext, build_child_context, summarize_result
from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    AttemptState,
    BudgetError,
    ChildLimits,
    IdempotencyConflict,
    MessageEnvelope,
    ProtocolError,
    Run,
    RunLimits,
    SettlementStatus,
    SwarmError,
    Task,
    TaskAttempt,
    TaskHandle,
    TaskResult,
    TaskSpec,
    TaskState,
    UnsupportedCapabilityError,
    UsageReceipt,
    canonical_digest,
    new_id,
    utcnow,
)
from pyagent_swarm.messaging import Event, EventBus, MailboxRouter
from pyagent_swarm.policy import AllocationLedger, PolicyEngine, RegistrationChecker, Reservation
from pyagent_swarm.protocols import (
    TaskLifecycle,
    research_report_v1,
    validate_result,
)
from pyagent_swarm.spec import SwarmPlan, compile_spec, load_spec_file
from pyagent_swarm.storage import InMemoryRunStore, RunStore, SqliteRunStore

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pyagent_swarm.backends import AgentBackend, BackendResult

__all__ = ["SwarmRuntime", "SwarmSession"]

# States after which a task never moves again.
_TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.TIMED_OUT,
    }
)

_DEFAULT_PROTOCOL = "research-report/v1"
_ROOT_DEFINITION_ID = "root@1.0.0"
_SESSION_AUTHORITY = frozenset({"spawn", "send", "wait", "cancel"})


def _is_postgres_dsn(value: str) -> bool:
    """True when ``value`` is a PostgreSQL DSN rather than a file path."""
    lowered = value.strip().lower()
    if lowered.startswith(("postgres://", "postgresql://")):
        return True
    return "host=" in lowered and "dbname=" in lowered


def _is_deepagents_backend(backend: Any) -> bool:
    """True when ``backend`` is a real DeepAgentsBackend instance."""
    try:
        from pyagent_swarm.backends.deepagents import DeepAgentsBackend
    except ImportError:
        return False
    return isinstance(backend, DeepAgentsBackend)


def _construct(cls: type, **kwargs: Any) -> Any:
    """Construct a sibling contract object, ignoring kwargs it does not accept.

    Unknown kwargs are dropped instead of raising TypeError, so small
    field drift in a sibling contract does not break the runtime. A
    required field that is missing still raises, which is the correct
    signal for the coordinator to reconcile.
    """
    try:
        names = {f.name for f in _dataclass_fields(cls)}
    except Exception:
        return cls(**kwargs)
    return cls(**{k: v for k, v in kwargs.items() if k in names})


def _definition_id(definition: AgentDefinition) -> str:
    return f"{definition.namespace}/{definition.name}@{definition.version}"


def _digest(payload: Any) -> str:
    """Canonical digest of a payload, with a stdlib fallback."""
    try:
        return str(canonical_digest(payload if isinstance(payload, dict) else {"v": payload}))
    except Exception:
        raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def _zero_usage() -> dict[str, int]:
    return {"input_tokens": 0, "output_tokens": 0, "price_minor": 0}


def _usage_dict(usage: Any) -> dict[str, int]:
    """Normalise a BackendResult usage value to the canonical three keys."""
    result = _zero_usage()
    if usage is None:
        return result
    if isinstance(usage, dict):
        for key in ("input_tokens", "output_tokens", "price_minor"):
            value = usage.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                result[key] = int(value)
        if result["input_tokens"] == 0 and result["output_tokens"] == 0:
            total = usage.get("tokens", usage.get("total_tokens"))
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                result["input_tokens"] = int(total)
        return result
    if isinstance(usage, (int, float)) and not isinstance(usage, bool):
        result["input_tokens"] = int(usage)
        return result
    for key in ("input_tokens", "output_tokens", "price_minor"):
        value = getattr(usage, key, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result[key] = int(value)
    return result


def _default_run_limits() -> RunLimits:
    """§16.1 limits, used whenever a caller supplies no RunLimits."""
    return RunLimits(
        max_depth=3,
        max_descendants=12,
        max_active_executions=4,
        max_attempts_per_task=2,
        total_tokens=100000,
        deadline_seconds=600,
    )


def _default_child_limits() -> ChildLimits:
    return ChildLimits(max_tokens=20000)


def _mock_research_handler(context: ChildContext, task: Task) -> dict[str, Any]:
    """Phase 1 local stand-in handler for ``deepagents`` researcher definitions.

    DeepAgentsBackend refuses by design until Phase 4, so the native mock
    handler stands in: it returns a well-formed research-report/v1 output
    (summary + two sources) derived from the task's question in its
    isolated child context.
    """
    task_input = getattr(context, "task_input", None) or {}
    question = ""
    if isinstance(task_input, dict):
        question = str(task_input.get("question", ""))
    elif task_input:
        question = str(task_input)
    summary = f"Research note on: {question}" if question else "Research note."
    return {
        "summary": summary,
        "sources": [
            "https://example.org/source-1",
            "https://example.org/source-2",
        ],
    }


def _default_root_output(task_input: Any) -> dict[str, Any]:
    return {"summary": str(task_input), "sources": []}


# Sources used by the shipped recursive-research example only. These are
# the example's declared fixtures (the same values run_example.py used);
# they are not evidence for any real workload.
_EXAMPLE_SOURCES = [
    "https://example.org/recursive-delegation",
    "https://example.org/bounded-budgets",
]


def recursive_research_coordinator_handler(
    runtime: SwarmRuntime, researcher: AgentDefinition
) -> Callable[[ChildContext, Task], dict[str, Any]]:
    """Coordinator handler for the shipped ``recursive-research`` workflow.

    Spawns one researcher, waits for it, and returns the combined
    summary + sources. This is the §23 first increment: one native root,
    one recursively spawning child, shared limits, structured results.
    """

    def handler(context: ChildContext, task: Task) -> dict[str, Any]:
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input.get("question", "")},
                protocol=_DEFAULT_PROTOCOL,
            ),
            limits=ChildLimits(max_tokens=20000),
            idempotency_key="research-1",
        )
        results = session.wait([handle], mode="all", timeout=60)
        child_summary = results[0].summary if results else "no result"
        return {
            "summary": f"Coordinated research: {child_summary}",
            "sources": list(_EXAMPLE_SOURCES),
        }

    return handler


def recursive_researcher_handler(
    runtime: SwarmRuntime, researcher: AgentDefinition
) -> Callable[[ChildContext, Task], dict[str, Any]]:
    """Researcher handler for the shipped ``recursive-research`` workflow.

    Spawns one deeper researcher while depth < 2, else answers directly
    as a leaf. Both cases return a well-formed research-report/v1 output.
    """

    def handler(context: ChildContext, task: Task) -> dict[str, Any]:
        question = context.task_input.get("question", "")
        if task.depth < 2:
            session = runtime.session_for(task)
            handle = session.spawn(
                researcher,
                TaskSpec(input={"question": question}, protocol=_DEFAULT_PROTOCOL),
                limits=ChildLimits(max_tokens=5000),
            )
            child_results = session.wait([handle], mode="all", timeout=60)
            child_summary = child_results[0].summary if child_results else "no result"
            return {
                "summary": f"Researched (depth {task.depth}): {child_summary}",
                "sources": list(_EXAMPLE_SOURCES),
            }
        return {
            "summary": f"Leaf research (depth {task.depth}) on: {question}",
            "sources": list(_EXAMPLE_SOURCES),
        }

    return handler


class _SlotPool:
    """Runs each task on its own thread, at most ``slots`` of them at once.

    A task blocked in ``wait()`` lends its slot back (:meth:`lend`), so
    waiting parents cannot starve the children they are waiting on.
    """

    def __init__(self, slots: int) -> None:
        self._slots = threading.Semaphore(slots)
        self._lock = threading.Lock()
        self._local = threading.local()
        self._running: set[str] = set()
        self._waits: dict[str, int] = {}

    def submit(self, task_id: str, fn: Callable[..., TaskResult], *args: Any) -> Future[TaskResult]:
        future: Future[TaskResult] = Future()
        threading.Thread(
            target=self._run,
            args=(future, task_id, fn, args),
            name=f"pyagent-swarm-{task_id}",
        ).start()
        return future

    def _run(
        self,
        future: Future[TaskResult],
        task_id: str,
        fn: Callable[..., TaskResult],
        args: tuple[Any, ...],
    ) -> None:
        with self._slots:
            if not future.set_running_or_notify_cancel():
                return
            self._local.task_id = task_id
            with self._lock:
                self._running.add(task_id)
            try:
                future.set_result(fn(*args))
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                with self._lock:
                    self._running.discard(task_id)

    @contextlib.contextmanager
    def lend(self, task_id: str | None) -> Iterator[None]:
        """Give up ``task_id``'s slot (default: this thread's task) while blocked."""
        task_id = task_id or getattr(self._local, "task_id", None)
        with self._lock:
            if task_id is None or task_id not in self._running:
                lent = False
            else:
                lent = True
                self._waits[task_id] = self._waits.get(task_id, 0) + 1
                if self._waits[task_id] == 1:
                    self._slots.release()
        try:
            yield
        finally:
            if lent:
                with self._lock:
                    self._waits[task_id] -= 1  # type: ignore[index]
                    last = not self._waits[task_id]  # type: ignore[index]
                if last:
                    self._slots.acquire()


class SwarmRuntime:
    """Governed runtime for one tenant's runs (plan §7).

    Owns agent definitions, run/task persistence (via a RunStore), the
    admission path, the execution thread pool, per-run allocation ledgers
    and policy engines, the event bus and the wait graph used for cycle
    detection.
    """

    def __init__(
        self,
        store: RunStore | None = None,
        backend: AgentBackend | None = None,
        tenant: str = "default",
        principal: str = "host",
        limits: RunLimits | None = None,
        max_active_executions: int | None = None,
        registry: RegistrationChecker | None = None,
    ) -> None:
        self.store: RunStore = store if store is not None else InMemoryRunStore()
        self.backend: AgentBackend = (
            backend if backend is not None else NativeBackend(MockModelDriver())
        )
        # Optional Phase 2 registry: when present, PolicyEngine requires a
        # live registration for every delegated definition (plan §9).
        # Without one, Phase 1 behaviour is preserved.
        self._registry = registry
        self.tenant = tenant
        self.principal = principal
        self.limits: RunLimits = limits if limits is not None else _default_run_limits()
        self.event_bus = EventBus()
        self.mailbox_router = MailboxRouter()

        workers = max_active_executions
        if workers is None:
            workers = getattr(self.limits, "max_active_executions", None) or 4
        self._executor = _SlotPool(max(1, int(workers)))

        self.definitions: dict[str, AgentDefinition] = {}
        self._ledgers: dict[str, AllocationLedger] = {}
        self._policies: dict[str, PolicyEngine] = {}
        self._runs: dict[str, Run] = {}
        self._tasks: dict[str, Task] = {}
        self._children: dict[str, set[str]] = {}
        self._contexts: dict[str, ChildContext] = {}
        self._task_definition: dict[str, AgentDefinition] = {}
        self._granted: dict[str, frozenset[str]] = {}
        self._task_limits: dict[str, ChildLimits] = {}
        self._futures: dict[str, Future[TaskResult]] = {}
        self._results: dict[str, TaskResult] = {}
        self._summaries: dict[str, str] = {}
        self._cancelled: set[str] = set()
        self._executing: set[str] = set()
        self._wait_graph: dict[str, set[str]] = {}
        self._run_idempotency: dict[str, str] = {}
        # Keyed by (run, parent task, key), so one parent's key never
        # returns another parent's child.
        self._spawn_idempotency: dict[tuple[str, str, str], str] = {}
        self._spawn_digests: dict[tuple[str, str, str], tuple[str, str]] = {}
        self._workflows: dict[str, str] = {}
        self._lock = threading.RLock()
        # A backend that polls for cancellation and was given no poller
        # polls this runtime.
        if getattr(self.backend, "is_cancelled", False) is None:
            setattr(self.backend, "is_cancelled", self.is_cancelled)  # noqa: B010

    def is_cancelled(self, task_id: str) -> bool:
        """True once cancellation of ``task_id`` has been requested."""
        return task_id in self._cancelled

    # -- definitions -----------------------------------------------------

    def register_definition(
        self,
        definition: AgentDefinition,
        handler: Callable[[ChildContext, Task], dict[str, Any]] | None = None,
    ) -> None:
        """Register an agent definition, optionally with a local handler.

        The handler is registered with the backend under the definition id
        ``{namespace}/{name}@{version}``. Handlers take
        ``(context, task)`` and return a result dict.
        """
        definition_id = _definition_id(definition)
        self.definitions[definition_id] = definition
        if handler is not None:
            self.backend.register_handler(definition_id, handler)

    def list_agents(self) -> list[AgentDefinition]:
        """All registered agent definitions."""
        return list(self.definitions.values())

    def _find_definition(self, name: str) -> AgentDefinition | None:
        for definition in self.definitions.values():
            if getattr(definition, "name", None) == name:
                return definition
        return None

    # -- runs ------------------------------------------------------------

    def create_run(
        self,
        input: dict[str, Any],
        limits: RunLimits | None = None,
        principal: str | None = None,
        idempotency_key: str | None = None,
        protocol: str = _DEFAULT_PROTOCOL,
    ) -> Run:
        """Create a run and its ADMITTED root task.

        Reusing an ``idempotency_key`` returns the existing run instead of
        creating a duplicate, including a run stored before a restart.
        """
        if idempotency_key is not None:
            existing = self._run_for_key(idempotency_key)
            if existing is not None:
                return existing
        run_limits = limits if limits is not None else self.limits
        run = Run(
            id=new_id("run"),
            tenant=self.tenant,
            principal=principal or self.principal,
            limits=run_limits,
            deadline=(
                utcnow() + timedelta(seconds=run_limits.deadline_seconds)
                if run_limits.deadline_seconds
                else None
            ),
        )
        root = Task(
            id=new_id("task"),
            run_id=run.id,
            parent_id=None,
            tenant=self.tenant,
            definition=_ROOT_DEFINITION_ID,
            input_digest=_digest(input),
            protocol=protocol,
            state=TaskState.ADMITTED,
            depth=0,
            owner=principal or self.principal,
            idempotency_key=idempotency_key,
            max_tokens=run_limits.total_tokens,
        )
        run.root_task_id = root.id
        self.store.save_run(run)
        self.store.save_task(root)
        ledger = AllocationLedger(run.id, run_limits)
        with self._lock:
            self._runs[run.id] = run
            self._tasks[root.id] = root
            self._ledgers[run.id] = ledger
            self._policies[run.id] = PolicyEngine(ledger, registry=self._registry)
            # Bare root: session authority only. _granted_for() grants the
            # host union while no definition executes the root, and the
            # executing definition's tools once run() assigns one.
            self._granted[root.id] = _SESSION_AUTHORITY
            self._task_limits[root.id] = ChildLimits(
                max_tokens=run_limits.total_tokens,
                deadline_seconds=run_limits.deadline_seconds,
            )
            if idempotency_key is not None:
                self._run_idempotency[idempotency_key] = run.id
        # Register the root with the mailbox router so peer-policy checks
        # know it (Phase 2: tasks must be registered to send/receive).
        self.mailbox_router.register_task(root.id, None)
        self._emit(
            "swarm.run.created",
            run.id,
            root.id,
            {"tenant": self.tenant, "principal": run.principal, "protocol": protocol},
        )
        return run

    def get_run(self, run_id: str) -> Run | None:
        """Fetch a run from the local index, else from the store."""
        run = self._runs.get(run_id)
        if run is not None:
            return run
        try:
            run = self.store.get_run(run_id)
        except Exception:
            run = None
        if run is not None:
            # A failure here must surface: a run without its ledger would
            # be a run without a budget.
            self._restore_run(run)
            return self._runs[run_id]
        return run

    def _run_for_key(self, idempotency_key: str) -> Run | None:
        existing_id = self._run_idempotency.get(idempotency_key)
        if existing_id is not None:
            return self.get_run(existing_id)
        for run in self.store.list_runs():
            if run.tenant != self.tenant or run.id in self._runs or not run.root_task_id:
                continue
            root = self.store.get_task(run.root_task_id)
            if root is not None and root.idempotency_key == idempotency_key:
                return self.get_run(run.id)
        return None

    def _restore_run(self, run: Run) -> None:
        """Rebuild a stored run's budget, tree and idempotency keys.

        Receipts give the settled spend. A task that never finished keeps
        its reservation until it is cancelled.
        """
        with self._lock:
            if run.id in self._runs:
                return
            tasks = self.store.list_tasks(run.id)
            settled_tokens = 0
            settled_cost = 0
            holds: list[Reservation] = []
            for task in tasks:
                receipts = self.store.get_receipts(task.id)
                settled_tokens += sum(r.input_tokens + r.output_tokens for r in receipts)
                settled_cost += sum(r.price_minor for r in receipts)
                self._tasks[task.id] = task
                self.mailbox_router.register_task(task.id, task.parent_id)
                is_root = task.parent_id is None
                self._task_limits[task.id] = ChildLimits(
                    max_tokens=task.max_tokens or run.limits.total_tokens,
                    max_cost_minor=task.max_cost_minor,
                    deadline_seconds=run.limits.deadline_seconds if is_root else None,
                )
                if task.state == TaskState.CANCELLED:
                    self._cancelled.add(task.id)
                if task.state in _TERMINAL_STATES:
                    summary = summarize_result(task.result or {})
                    self._results[task.id] = TaskResult(
                        task_id=task.id,
                        status=task.state,
                        summary=summary["summary"],
                        sources=summary["sources"],
                        output=task.result or {},
                        usage_receipt_ids=[r.id for r in receipts],
                    )
                    self._summaries[task.id] = summary["summary"]
                if is_root:
                    self._granted[task.id] = _SESSION_AUTHORITY
                    if task.idempotency_key is not None:
                        self._run_idempotency[task.idempotency_key] = run.id
                    continue
                self._children.setdefault(str(task.parent_id), set()).add(task.id)
                if task.state not in _TERMINAL_STATES:
                    holds.append(Reservation(task.id, task.max_tokens, task.max_cost_minor or 0))
                if task.idempotency_key is not None:
                    key = (run.id, str(task.parent_id), task.idempotency_key)
                    self._spawn_idempotency[key] = task.id
                    self._spawn_digests[key] = (task.definition, task.input_digest)
            ledger = AllocationLedger(run.id, run.limits)
            descendants = sum(1 for t in tasks if t.parent_id is not None)
            ledger.restore(settled_tokens, settled_cost, holds, descendants)
            self._ledgers[run.id] = ledger
            self._policies[run.id] = PolicyEngine(ledger, registry=self._registry)
            self._runs[run.id] = run

    def session_for(self, task: Task) -> SwarmSession:
        """Bind a SwarmSession to a task with the standard authority set."""
        return SwarmSession(self, task, _SESSION_AUTHORITY)

    def run(
        self, workflow: str, input: dict[str, Any], idempotency_key: str | None = None
    ) -> TaskResult:
        """Run a workflow synchronously and return the root task's result.

        Creates the run, then executes the root task with the registered
        ``coordinator`` definition when present, else with the default root
        handler (``{"summary": str(input), "sources": []}``). Waits until
        the run's deadline; at the deadline the whole run is cancelled.
        Raises :class:`SwarmError` for a run that a restart interrupted
        mid-execution, rather than executing it a second time.
        """
        run = self.create_run(input, idempotency_key=idempotency_key)
        self._workflows[run.id] = workflow
        root = self._root_task(run.id)
        if root is None:
            raise SwarmError(f"run {run.id} has no root task")
        with self._lock:
            root = self._tasks.get(root.id, root)
            existing_result = self._results.get(root.id)
            if existing_result is not None and root.state in _TERMINAL_STATES:
                return existing_result
            future = self._futures.get(root.id)
            if future is None:
                if root.state != TaskState.ADMITTED:
                    raise SwarmError(
                        f"run {run.id} was interrupted with its root task "
                        f"{root.state.value}; reconcile or cancel it before running it again"
                    )
                coordinator = self._find_definition("coordinator")
                task_spec = TaskSpec(
                    input=input,
                    protocol=_DEFAULT_PROTOCOL,
                    definition=_definition_id(coordinator) if coordinator else _ROOT_DEFINITION_ID,
                )
                future = self._executor.submit(
                    root.id, self._execute_task, root, coordinator, task_spec
                )
                self._futures[root.id] = future
        remaining = max(0.0, (run.deadline - utcnow()).total_seconds()) if run.deadline else None
        try:
            return future.result(timeout=remaining)
        except TimeoutError:
            # Cancellation is cooperative: a handler already running is not
            # killed, but nothing new starts and its result is discarded.
            self.cancel_task(root.id, "run deadline exceeded")
            return TaskResult(
                task_id=root.id,
                status=TaskState.FAILED,
                summary=f"run deadline exceeded after {run.limits.deadline_seconds}s; "
                "the run was cancelled",
                sources=[],
                output={},
                usage_receipt_ids=[],
            )

    @staticmethod
    def _past_deadline(run: Run | None) -> bool:
        return run is not None and run.deadline is not None and utcnow() >= run.deadline

    # -- construction from specs ------------------------------------------

    @classmethod
    def from_spec(
        cls,
        plan: SwarmPlan,
        store: RunStore | None = None,
        tenant: str = "default",
        model: Any | None = None,
        backend: AgentBackend | None = None,
    ) -> SwarmRuntime:
        """Build a runtime from a compiled SwarmPlan.

        Definitions whose backend is ``deepagents`` run on the real
        :class:`DeepAgentsBackend` when one is available: either the
        caller passes it as ``backend``, or a ``model`` is given and
        the ``deepagents`` extra is installed (pinned
        ``deepagents==0.7.44``), in which case the backend is built
        here with a delegate that turns ``swarm_spawn`` into admitted
        Swarm children. Without a model or the SDK, deepagents
        definitions fall back to the native mock handler — the Phase 1
        local stand-in — so specs still run without the extra.

        For the shipped ``recursive-research`` workflow only, the
        coordinator and researcher also get the canonical example
        handlers (spawn / wait / combine, §23): without them the CLI
        ``run`` path has no handler to execute, and the run fails
        validation. Any other workflow keeps the behaviour above, and
        definitions without a handler fall back to the model driver.
        """
        limits = _construct(RunLimits, **(getattr(plan, "limits", None) or {}))
        if store is None:
            store = cls._store_for_plan(plan)
        runtime = cls(store=store, tenant=tenant, limits=limits, backend=backend)
        agents = list(getattr(plan, "agents", None) or [])
        is_example = getattr(plan, "workflow", None) == "recursive-research"
        researcher = next((d for d in agents if d.name != "coordinator"), None)
        has_deepagents = any(
            (getattr(d, "backend", None) or "native") == "deepagents" for d in agents
        )
        real_deep_backend = False
        if has_deepagents:
            if backend is not None:
                real_deep_backend = _is_deepagents_backend(backend)
            elif model is not None:
                real_deep_backend = cls._attach_deepagents_backend(runtime, model)
        for definition in agents:
            backend_name = getattr(definition, "backend", None) or "native"
            if is_example and definition.name == "coordinator" and researcher is not None:
                runtime.register_definition(
                    definition,
                    handler=recursive_research_coordinator_handler(runtime, researcher),
                )
            elif is_example and definition.name == "researcher":
                runtime.register_definition(
                    definition,
                    handler=recursive_researcher_handler(runtime, definition),
                )
            elif backend_name == "deepagents":
                if real_deep_backend:
                    # The real backend executes the definition; no mock.
                    runtime.register_definition(definition)
                else:
                    runtime.register_definition(definition, handler=_mock_research_handler)
            else:
                runtime.register_definition(definition)
        return runtime

    @staticmethod
    def _attach_deepagents_backend(runtime: SwarmRuntime, model: Any) -> bool:
        """Swap in a real DeepAgentsBackend; True when the swap happened.

        The delegate closure turns a ``swarm_spawn`` call into an
        admitted Swarm child via the runtime's own session, so Deep
        Agents delegation stays under admission and budget controls.
        Returns False (and leaves the native backend in place) when
        the SDK is not installed or its version is not the pinned one.
        """
        try:
            from pyagent_swarm.backends.deepagents import DeepAgentsBackend
        except ImportError:
            return False
        if not DeepAgentsBackend.check()["installed"]:
            return False

        def delegate(
            *,
            parent_task_id: str,
            definition_id: str,
            task_input: dict[str, Any],
            limits: dict[str, Any],
            idempotency_key: str | None,
        ) -> dict[str, Any]:
            parent = runtime.get_task(parent_task_id)
            if parent is None:
                raise AdmissionError(f"unknown parent task {parent_task_id}")
            session = runtime.session_for(parent)
            definition = runtime.definitions[definition_id]
            handle = session.spawn(
                definition,
                TaskSpec(input=task_input, protocol=_DEFAULT_PROTOCOL),
                limits=ChildLimits(max_tokens=limits["max_tokens"]),
                idempotency_key=idempotency_key,
            )
            results = session.wait([handle], mode="all", timeout=120)
            output = dict(results[0].output or {})
            output["task_id"] = handle.task_id
            return output

        native = runtime.backend if isinstance(runtime.backend, NativeBackend) else None
        try:
            runtime.backend = DeepAgentsBackend(
                model,
                delegate=delegate,
                native_backend=native,
                is_cancelled=runtime.is_cancelled,
            )
        except UnsupportedCapabilityError:
            return False
        return True

    @staticmethod
    def _store_for_plan(plan: SwarmPlan) -> RunStore:
        """Use the plan's storage path; else an in-memory store.

        A Postgres DSN selects PostgresRunStore (Phase 3); any other
        path is a SQLite file path. A store that cannot be opened raises
        :class:`SwarmError`: falling back to memory would silently drop
        durability.
        """
        path = getattr(plan, "storage_path", None)
        if not path or path == ":memory:":
            return InMemoryRunStore()
        if _is_postgres_dsn(path):
            try:
                from pyagent_swarm.postgres_store import PostgresRunStore

                # PostgresRunStore implements the RunStore interface
                # without subclassing it (postgres_store.py is outside
                # this change); the cast records that structural match
                # and is erased at runtime.
                return cast("RunStore", PostgresRunStore(path))
            except Exception as exc:
                # The DSN may carry a password, so it is not repeated here.
                raise SwarmError(
                    f"could not open the plan's Postgres store: {type(exc).__name__}"
                ) from exc
        try:
            parent = Path(path).parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
            return SqliteRunStore(path)
        except Exception as exc:
            raise SwarmError(f"could not open the plan's SQLite store {path!r}: {exc}") from exc

    @classmethod
    def from_blueprint(
        cls,
        path: str,
        store: RunStore | None = None,
        tenant: str = "default",
        model: Any | None = None,
        backend: AgentBackend | None = None,
    ) -> SwarmRuntime:
        """Load a blueprint file, compile it, and build a runtime."""
        spec: dict[str, Any] = load_spec_file(path)
        plan = compile_spec(spec)
        return cls.from_spec(plan, store=store, tenant=tenant, model=model, backend=backend)

    def _granted_for(self, task: Task) -> frozenset[str]:
        """Permissions a task may delegate: its executing definition's
        tools plus the session authority.

        A task executing with a definition acts with that definition's
        tools. A bare root task (no definition executing yet) is the
        trusted host principal, so it holds the tools of every registered
        definition. Otherwise the permissions recorded when the task was
        spawned are used.
        """
        executing = self._task_definition.get(task.id)
        if executing is not None:
            return frozenset(getattr(executing, "tools", ()) or ()) | _SESSION_AUTHORITY
        if getattr(task, "parent_id", None) is None:
            tools: set[str] = set()
            for definition in self.definitions.values():
                tools.update(getattr(definition, "tools", ()) or ())
            return frozenset(tools) | _SESSION_AUTHORITY
        return self._granted.get(task.id, _SESSION_AUTHORITY)

    # -- spawning: the single admission path (plan §7.2) -------------------

    def spawn_child(
        self,
        parent_task: Task,
        definition: AgentDefinition,
        task_spec: TaskSpec,
        child_limits: ChildLimits | None = None,
        idempotency_key: str | None = None,
    ) -> TaskHandle:
        """Admit and dispatch one child task; the ONLY admission path.

        Steps: (a) idempotency — a key repeated by the same parent with the
        same definition and input returns the existing handle, anything
        else under that key raises :class:`IdempotencyConflict`; the
        definition must equal the registered one with the same id;
        (b) permission check — the child's declared tools must be a
        subset of the parent's granted permissions — then policy
        admission (depth, descendants, limits, deadline), with requested
        limits capped to the parent's; (c)
        ledger reservation; (d) task commit + ``swarm.task.created``;
        (e) dispatch to the worker pool and return the handle immediately.
        On any admission failure nothing is created and no reservation
        is held.
        """
        run = self.get_run(parent_task.run_id)
        if run is None:
            raise AdmissionError(f"unknown run {parent_task.run_id}")
        # The handler is chosen by id, so permissions must be checked against
        # the registered definition, never a caller-built look-alike.
        definition_id = _definition_id(definition)
        registered = self.definitions.get(definition_id)
        if registered is None or registered != definition:
            raise AdmissionError(f"{definition_id} does not match a registered definition")
        definition = registered
        limits = child_limits if child_limits is not None else _default_child_limits()
        digest = _digest(getattr(task_spec, "input", None))
        task_id = new_id("task")
        with self._lock:
            # Checked under the lock cancel_task takes, so a child is either
            # refused here or seen by the cancellation.
            current_parent = self._tasks.get(parent_task.id, parent_task)
            if parent_task.id in self._cancelled or current_parent.state in _TERMINAL_STATES:
                state = (
                    TaskState.CANCELLED
                    if parent_task.id in self._cancelled
                    else current_parent.state
                )
                raise AdmissionError(
                    f"cannot spawn from terminal parent task {parent_task.id} (state {state.value})"
                )
            if idempotency_key is not None:
                key = (parent_task.run_id, parent_task.id, idempotency_key)
                existing_id = self._spawn_idempotency.get(key)
                if existing_id is not None:
                    existing = self._tasks.get(existing_id)
                    if existing is not None:
                        if self._spawn_digests.get(key) != (definition_id, digest):
                            raise IdempotencyConflict(
                                existing_id,
                                f"idempotency key {idempotency_key!r} reused with "
                                "a different definition or input",
                            )
                        return TaskHandle(
                            task_id=existing.id,
                            run_id=existing.run_id,
                            tenant=self.tenant,
                        )
            if self._past_deadline(run):
                raise AdmissionError(f"run {run.id} is past its deadline")
            parent_limits = self._task_limits.get(parent_task.id) or ChildLimits(
                max_tokens=run.limits.total_tokens,
                deadline_seconds=run.limits.deadline_seconds,
            )
            capped = PolicyEngine.validate_child_limits(parent_limits, limits)
            parent_granted = self._granted_for(current_parent)
            requested = frozenset(getattr(definition, "tools", ()) or ())
            PolicyEngine.check_permissions(requested, parent_granted)
            ledger = self._ledgers.get(run.id)
            policy = self._policies.get(run.id)
            if ledger is None or policy is None:
                raise AdmissionError(f"no allocation ledger for run {run.id}")
            child_granted = requested | _SESSION_AUTHORITY
            # (b) policy admission — raises AdmissionError/BudgetError.
            policy.admit(
                parent_task=current_parent,
                definition=definition,
                child_limits=capped,
                depth=current_parent.depth + 1,
                permissions=child_granted,
                parent_deadline_seconds=parent_limits.deadline_seconds,
            )
            # (c) ledger reservation.
            ledger.reserve(task_id, capped.max_tokens, capped.max_cost_minor or 0)
            # (d) commit the task.
            if not getattr(task_spec, "definition", None):
                task_spec.definition = definition_id
            task = Task(
                id=task_id,
                run_id=run.id,
                parent_id=parent_task.id,
                tenant=current_parent.tenant or self.tenant,
                definition=definition_id,
                input_digest=digest,
                protocol=getattr(task_spec, "protocol", None) or _DEFAULT_PROTOCOL,
                state=TaskState.ADMITTED,
                depth=current_parent.depth + 1,
                owner=parent_task.id,
                idempotency_key=idempotency_key,
                max_tokens=capped.max_tokens,
                max_cost_minor=capped.max_cost_minor,
            )
            try:
                self.store.save_task(task)
            except Exception:
                ledger.release(task_id)
                raise
            self._tasks[task.id] = task
            self._children.setdefault(parent_task.id, set()).add(task.id)
            self._granted[task.id] = child_granted
            self._task_limits[task.id] = capped
            # Register the child with the mailbox router (Phase 2 peer
            # policy is checked against this parent/child tree).
            self.mailbox_router.register_task(task.id, parent_task.id)
            ledger.record_descendant()
            if idempotency_key is not None:
                key = (parent_task.run_id, parent_task.id, idempotency_key)
                self._spawn_idempotency[key] = task.id
                self._spawn_digests[key] = (definition_id, digest)
        self._emit(
            "swarm.task.created",
            run.id,
            task.id,
            {"parent_task_id": parent_task.id, "definition_id": definition_id, "depth": task.depth},
        )
        # (e) dispatch; the handle is returned immediately.
        future = self._executor.submit(task.id, self._execute_task, task, definition, task_spec)
        with self._lock:
            self._futures[task.id] = future
        return TaskHandle(task_id=task.id, run_id=run.id, tenant=self.tenant)

    # -- execution ---------------------------------------------------------

    def _execute_task(
        self, task: Task, definition: AgentDefinition | None, task_spec: TaskSpec
    ) -> TaskResult:
        """Worker entry point: run one task and always return a TaskResult.

        Backend exceptions never escape as a bare Future exception; they
        are recorded as a FAILED result so ``wait()`` can report them.
        """
        try:
            return self._execute_task_inner(task, definition, task_spec)
        except Exception as exc:  # last-resort guard around lifecycle bookkeeping
            error = str(exc) or exc.__class__.__name__
            with contextlib.suppress(Exception):
                self._settle(task, _zero_usage())
            return self._complete(
                task,
                TaskState.FAILED,
                {},
                _zero_usage(),
                error,
                None,
                fencing_token=new_id("fence"),
            )

    def _execute_task_inner(
        self, task: Task, definition: AgentDefinition | None, task_spec: TaskSpec
    ) -> TaskResult:
        if task.id in self._cancelled:
            return self._finish_cancelled(task)
        run = self.get_run(task.run_id)
        if definition is not None:
            self._task_definition[task.id] = definition
        attempt = TaskAttempt(
            id=new_id("att"),
            task_id=task.id,
            attempt_number=1,
            lease_token=new_id("lease"),
            fencing_token=new_id("fence"),
            state=AttemptState.RUNNING,
        )
        with self._lock:
            # Atomic with cancel_task: either it sees this task executing
            # and leaves the reservation to us, or we see the cancellation.
            cancelled = task.id in self._cancelled
            if not cancelled:
                self.store.save_attempt(attempt)
                task = self._transition(
                    task, TaskState.RUNNING, fencing_token=attempt.fencing_token
                )
                self._executing.add(task.id)
        if cancelled:  # finished outside the lock: it emits an event
            return self._finish_cancelled(task)
        ledger = self._ledgers.get(task.run_id)
        if ledger is not None:
            ledger.increment_active_executions()
        output: dict[str, Any] = {}
        usage = _zero_usage()
        error: str | None = None
        try:
            if self._past_deadline(run):
                error = "run deadline exceeded before the task started"
            elif definition is None:
                # Default root handler (host stub, not an agent result):
                # accepted as-is, so it is not protocol-validated.
                output = _default_root_output(getattr(task_spec, "input", None))
            else:
                parent_context = self._contexts.get(task.parent_id or "")
                task_input = getattr(task_spec, "input", None) or {}
                context = build_child_context(parent_context, task, dict(task_input))
                self._contexts[task.id] = context
                result: BackendResult = self.backend.execute(attempt, definition, task, context)
                output = result.output if isinstance(result.output, dict) else {}
                usage = _usage_dict(result.usage)
                attempt.backend_id = result.backend_id
                attempt.checkpoint_ref = result.checkpoint_ref
                self.store.save_attempt(attempt)
                handler_error = output.get("error")
                if handler_error:
                    error = str(handler_error)
                elif self._past_deadline(run):
                    error = "run deadline exceeded"
            if task.id in self._cancelled:
                attempt.state = AttemptState.CANCELLED
                self.store.save_attempt(attempt)
                self._settle(task, usage)
                receipt = UsageReceipt(
                    id=new_id("rcpt"),
                    operation_id=attempt.id,
                    attempt_id=attempt.id,
                    task_id=task.id,
                    input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"],
                    price_minor=usage["price_minor"],
                    settlement_status=SettlementStatus.SETTLED,
                )
                self.store.save_receipt(receipt)
                return self._finish_cancelled(task, receipt.id)
            if (
                definition is not None
                and error is None
                and getattr(task, "protocol", None) == _DEFAULT_PROTOCOL
            ):
                if not isinstance(output, dict):
                    error = "output must be an object with summary and sources"
                else:
                    errors = validate_result(research_report_v1(), output)
                    if errors:
                        error = "; ".join(errors)
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
            usage = _zero_usage()
        finally:
            if ledger is not None:
                ledger.decrement_active_executions()
        budget_error = self._settle(task, usage)
        error = error or budget_error
        receipt = UsageReceipt(
            id=new_id("rcpt"),
            operation_id=attempt.id,
            attempt_id=attempt.id,
            task_id=task.id,
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            price_minor=usage["price_minor"],
            settlement_status=SettlementStatus.SETTLED,
        )
        self.store.save_receipt(receipt)
        attempt.state = AttemptState.FAILED if error is not None else AttemptState.SUCCEEDED
        attempt.outcome = error or "succeeded"
        self.store.save_attempt(attempt)
        if error is not None:
            return self._complete(
                task,
                TaskState.FAILED,
                output,
                usage,
                error,
                receipt.id,
                fencing_token=attempt.fencing_token,
            )
        return self._complete(
            task,
            TaskState.SUCCEEDED,
            output,
            usage,
            None,
            receipt.id,
            fencing_token=attempt.fencing_token,
        )

    def _complete(
        self,
        task: Task,
        state: TaskState,
        output: dict[str, Any],
        usage: dict[str, int],
        error: str | None,
        receipt_id: str | None,
        *,
        fencing_token: str,
    ) -> TaskResult:
        output = output if isinstance(output, dict) else {"text": str(output)}
        if task.id in self._cancelled:
            # Cancelled while this completion was in flight: the
            # cancellation wins over the computed outcome.
            return self._finish_cancelled(task)
        summary_data = summarize_result(output)
        result = TaskResult(
            task_id=task.id,
            status=state,
            summary=summary_data["summary"],
            sources=summary_data["sources"],
            output=output,
            usage_receipt_ids=[receipt_id] if receipt_id else [],
        )
        with self._lock:
            self._results[task.id] = result
            self._summaries[task.id] = summary_data["summary"]
        task.result = output
        task.error = error
        try:
            task = self._transition(task, state, fencing_token=fencing_token)
        except ProtocolError:
            current = self._tasks.get(task.id)
            if current is not None and current.state in _TERMINAL_STATES:
                if current.state == TaskState.CANCELLED or task.id in self._cancelled:
                    # Cancelled concurrently with this completion:
                    # the cancellation wins.
                    return self._finish_cancelled(task)
                # Already terminal (e.g. cancelled concurrently): the
                # stored result stands; record output/error on the
                # terminal record and do not re-raise.
                current.result = output
                current.error = error
                self.store.save_task(current)
                task = current
            else:
                raise
        self._emit(
            "swarm.task.completed",
            task.run_id,
            task.id,
            {"state": getattr(state, "value", str(state)), "error": error, "usage": usage},
        )
        return result

    def _finish_cancelled(self, task: Task, receipt_id: str | None = None) -> TaskResult:
        result = TaskResult(
            task_id=task.id,
            status=TaskState.CANCELLED,
            summary="",
            sources=[],
            output={},
            usage_receipt_ids=[receipt_id] if receipt_id else [],
        )
        with self._lock:
            self._results[task.id] = result
        current = self._tasks.get(task.id, task)
        if current.state != TaskState.CANCELLED:
            with contextlib.suppress(ProtocolError):  # already terminal
                self._transition(current, TaskState.CANCELLED, fencing_token=new_id("fence"))
        self._emit(
            "swarm.task.completed",
            task.run_id,
            task.id,
            {"state": TaskState.CANCELLED.value, "error": "cancelled", "usage": _zero_usage()},
        )
        return result

    # -- waiting -----------------------------------------------------------

    def wait(
        self,
        handles: list[TaskHandle],
        mode: str = "all",
        timeout: float | None = None,
        waiter_task_id: str | None = None,
    ) -> list[TaskResult]:
        """Wait for child tasks; never blocks forever on a timeout.

        ``mode="all"`` waits for every handle, ``mode="any"`` returns as
        soon as one completes. An elapsed timeout returns only the results
        that completed. A wait cycle (the waiter already transitively waits
        on a target, or waits on itself) raises :class:`ProtocolError`.

        A task that waits lends its execution slot until the wait returns,
        so its children can run however many parents are waiting. It takes
        a slot back before returning, which may be after the timeout when
        every slot is busy.
        """
        if mode not in ("all", "any"):
            raise ProtocolError(f"unknown wait mode {mode!r}")
        targets = [h.task_id for h in handles]
        if waiter_task_id is not None:
            with self._lock:
                if self._would_cycle(waiter_task_id, targets):
                    raise ProtocolError(
                        f"wait cycle detected: task {waiter_task_id} waits on "
                        f"{targets} which already wait on it"
                    )
                self._wait_graph.setdefault(waiter_task_id, set()).update(targets)
        try:
            with self._lock:
                futures = [self._futures.get(t) for t in targets]
            pending = [f for f in futures if f is not None and not f.done()]
            if pending:
                with self._executor.lend(waiter_task_id):
                    _futures_wait(
                        pending,
                        timeout=timeout,
                        return_when=FIRST_COMPLETED if mode == "any" else ALL_COMPLETED,
                    )
            results: list[TaskResult] = []
            for task_id, future in zip(targets, futures, strict=True):
                if future is None:
                    with self._lock:
                        stored = self._results.get(task_id)
                    if stored is not None:
                        results.append(stored)
                    continue
                if not future.done():
                    continue  # timeout: return only what completed
                try:
                    results.append(future.result())
                except Exception as exc:  # pragma: no cover - guarded in _execute_task
                    with self._lock:
                        stored = self._results.get(task_id)
                    if stored is not None:
                        results.append(stored)
                    else:
                        results.append(
                            TaskResult(
                                task_id=task_id,
                                status=TaskState.FAILED,
                                summary=str(exc) or exc.__class__.__name__,
                                sources=[],
                                output={},
                                usage_receipt_ids=[],
                            )
                        )
            return results
        finally:
            if waiter_task_id is not None:
                with self._lock:
                    edges = self._wait_graph.get(waiter_task_id)
                    if edges is not None:
                        edges.difference_update(targets)
                        if not edges:
                            del self._wait_graph[waiter_task_id]

    def _is_descendant(self, task_id: str, ancestor_id: str) -> bool:
        task = self.get_task(task_id)
        while task is not None and task.parent_id is not None:
            if task.parent_id == ancestor_id:
                return True
            task = self.get_task(task.parent_id)
        return False

    def _would_cycle(self, waiter: str, targets: list[str]) -> bool:
        if waiter in targets:
            return True
        seen: set[str] = set()
        frontier = list(targets)
        while frontier:
            current = frontier.pop()
            if current == waiter:
                return True
            if current in seen:
                continue
            seen.add(current)
            frontier.extend(self._wait_graph.get(current, ()))
        return False

    # -- cancellation ------------------------------------------------------

    def cancel_task(self, task_id: str, reason: str) -> Task:
        """Cancel a task and propagate cancellation to owned descendants.

        Cancelling a terminal task is a no-op returning the task. Running
        workers are cancelled cooperatively: the cancellation is recorded,
        the worker keeps the CANCELLED state when its backend call returns,
        and its reservation is held until it reports what it used.
        """
        task = self.get_task(task_id)
        if task is None:
            raise SwarmError(f"unknown task {task_id}")
        self.get_run(task.run_id)  # restores the tree and ledger after a restart
        task = self.get_task(task_id) or task
        if task.state in _TERMINAL_STATES:
            return task
        with self._lock:
            # Marked before listing children: no spawn can slip in between.
            self._cancelled.add(task_id)
            children = list(self._children.get(task_id, ()))
        for child_id in children:
            with contextlib.suppress(SwarmError):
                self.cancel_task(child_id, reason)
        with self._lock:
            future = self._futures.get(task_id)
            self._results[task_id] = TaskResult(
                task_id=task.id,
                status=TaskState.CANCELLED,
                summary="",
                sources=[],
                output={},
                usage_receipt_ids=[],
            )
        if future is not None:
            future.cancel()
        with self._lock:
            ledger = self._ledgers.get(task.run_id)
            if ledger is not None and task_id not in self._executing:
                ledger.release(task_id)
            task = self._tasks.get(task_id, task)
            try:
                task = self._transition(task, TaskState.CANCELLED, fencing_token=new_id("fence"))
            except ProtocolError:
                current = self._tasks.get(task_id)
                if current is not None and current.state in _TERMINAL_STATES:
                    task = current
                else:
                    raise
        self._emit(
            "swarm.task.cancelled",
            task.run_id,
            task.id,
            {"reason": reason},
        )
        return task

    # -- inspection --------------------------------------------------------

    def get_task(self, task_id: str) -> Task | None:
        """Fetch a task from the local index, else from the store."""
        task = self._tasks.get(task_id)
        if task is not None:
            return task
        try:
            task = self.store.get_task(task_id)
        except Exception:
            task = None
        if task is not None:
            self._tasks[task_id] = task
        return task

    def task_tree(self, run_id: str) -> dict[str, Any]:
        """Nested ``{"task": Task, "children": [...]}`` tree for a run."""
        tasks = self._tasks_for_run(run_id)
        by_parent: dict[str | None, list[Task]] = {}
        for task in tasks:
            by_parent.setdefault(getattr(task, "parent_id", None), []).append(task)

        def build(task: Task) -> dict[str, Any]:
            return {
                "task": task,
                "children": [build(child) for child in by_parent.get(task.id, [])],
            }

        roots = by_parent.get(None, [])
        if len(roots) == 1:
            return build(roots[0])
        if roots:
            return {"task": None, "children": [build(root) for root in roots]}
        return {"task": None, "children": []}

    def task_tree_text(self, run_id: str) -> str:
        """Indented rendering of a run's task tree with state + summary."""
        lines: list[str] = []

        def render(node: dict[str, Any], indent: int) -> None:
            task = node["task"]
            if task is None:
                for child in node["children"]:
                    render(child, indent)
                return
            state = str(getattr(task.state, "value", task.state)).lower()
            summary = self._summaries.get(task.id)
            definition = getattr(task, "definition", "")
            line = f"{'  ' * indent}{task.id} [{state}] {definition}"
            if summary:
                line += f" — {summary}"
            lines.append(line)
            for child in node["children"]:
                render(child, indent + 1)

        render(self.task_tree(run_id), 0)
        return "\n".join(lines)

    # -- internal helpers --------------------------------------------------

    def _root_task(self, run_id: str) -> Task | None:
        run = self._runs.get(run_id)
        if run is not None and run.root_task_id:
            task = self._tasks.get(run.root_task_id)
            if task is not None:
                return task
        for task in self._tasks.values():
            if task.run_id == run_id and getattr(task, "parent_id", None) is None:
                return task
        return None

    def _tasks_for_run(self, run_id: str) -> list[Task]:
        with contextlib.suppress(Exception):
            stored = self.store.list_tasks(run_id)
            if stored:
                return list(stored)
        return [t for t in self._tasks.values() if t.run_id == run_id]

    def _transition(self, task: Task, new_state: TaskState, *, fencing_token: str) -> Task:
        """Move a task through TaskLifecycle and persist the new record.

        Returns the NEW task (lifecycle transitions never mutate in
        place); the runtime index is updated to it. Raises
        :class:`ProtocolError` on an illegal or terminal transition.
        """
        new_task = TaskLifecycle.transition(task, new_state, fencing_token)
        with self._lock:
            self._tasks[new_task.id] = new_task
        self.store.save_task(new_task)
        return new_task

    def _settle(self, task: Task, usage: dict[str, int]) -> str | None:
        """Record actual usage; return why it broke a budget, if it did."""
        tokens = usage["input_tokens"] + usage["output_tokens"]
        error: str | None = None
        limits = self._task_limits.get(task.id)
        if limits is not None and tokens > limits.max_tokens:
            error = f"task token budget exceeded: used {tokens} > max_tokens {limits.max_tokens}"
        cost = usage["price_minor"]
        cap = limits.max_cost_minor if limits is not None else None
        if cap is not None and cost > cap:
            error = f"task cost budget exceeded: used {cost} > max_cost_minor {cap}"
        with self._lock:
            # Together, so a cancellation cannot release the hold in between.
            self._executing.discard(task.id)
            ledger = self._ledgers.get(task.run_id)
            if ledger is not None:
                try:
                    ledger.settle(task.id, tokens, usage["price_minor"])
                except BudgetError as exc:
                    error = str(exc)
        return error

    def _emit(self, event_type: str, run_id: str, task_id: str, payload: dict[str, Any]) -> None:
        """Fan an event out to the EventBus (best-effort telemetry)."""
        # Event fan-out must never fail the task.
        with contextlib.suppress(Exception):
            self.event_bus.emit(event_type, run_id, task_id, payload)


class SwarmSession:
    """Agent-facing API for one task (plan §7.1).

    Bound to a runtime and a task. The session is the only way an agent
    spawns, delegates, messages, waits on, or cancels work; every call
    goes through the runtime's governed paths.
    """

    def __init__(self, runtime: SwarmRuntime, task: Task, authority: frozenset[str]) -> None:
        self.runtime = runtime
        self.task = task
        self.authority = authority

    def _require_authority(self, action: str) -> None:
        if action not in self.authority:
            raise AdmissionError(f"task {self.task.id} has no {action!r} authority")

    def _require_owned(self, action: str, handle: TaskHandle, *, allow_self: bool = False) -> None:
        self._require_authority(action)
        if allow_self and handle.task_id == self.task.id:
            return
        if not self.runtime._is_descendant(handle.task_id, self.task.id):
            raise AdmissionError(
                f"task {self.task.id} may not {action} {handle.task_id}: not its descendant"
            )

    def spawn(
        self,
        definition: AgentDefinition,
        task: TaskSpec,
        limits: ChildLimits | None = None,
        idempotency_key: str | None = None,
    ) -> TaskHandle:
        """Create a managed child activation under this session's task."""
        self._require_authority("spawn")
        return self.runtime.spawn_child(self.task, definition, task, limits, idempotency_key)

    def delegate(
        self,
        registration: Any,
        task: TaskSpec,
        limits: ChildLimits | None = None,
        idempotency_key: str | None = None,
    ) -> TaskHandle:
        """Assign work to an existing registered agent.

        Phase 1 supports local registrations only: the definition is
        looked up by ``registration.definition_digest`` among the
        runtime's registered definitions. Anything else raises
        :class:`AdmissionError` ("remote delegation not enabled in
        Phase 1").
        """
        self._require_authority("spawn")
        digest = getattr(registration, "definition_digest", None)
        if digest is None and isinstance(registration, str):
            digest = registration
        if digest is not None:
            for definition in self.runtime.definitions.values():
                if definition.digest == digest:
                    return self.runtime.spawn_child(
                        self.task, definition, task, limits, idempotency_key
                    )
        raise AdmissionError("remote delegation not enabled in Phase 1")

    def send(self, handle: TaskHandle, message: dict[str, Any]) -> None:
        """Send a message to a child task via its mailbox.

        The envelope carries the §11 fields. Mailbox refusals (a full
        mailbox, an idempotency conflict) propagate to the caller; the
        envelope is also recorded in the durable store outbox on a
        best-effort basis.
        """
        self._require_authority("send")
        envelope = MessageEnvelope(
            envelope_version="1",
            message_id=new_id("msg"),
            run_id=handle.run_id,
            task_id=handle.task_id,
            sender=self.task.id,
            recipient=handle.task_id,
            protocol_id=_DEFAULT_PROTOCOL,
            kind=message.get("kind", "request"),
            payload=dict(message),
        )
        self.runtime.mailbox_router.send(envelope)
        with contextlib.suppress(Exception):
            self.runtime.store.save_message(envelope)
        with contextlib.suppress(Exception):
            self.runtime.store.outbox_add(envelope)

    def wait(
        self,
        handles: list[TaskHandle],
        mode: str = "all",
        timeout: float | None = None,
    ) -> list[TaskResult]:
        """Wait for descendant tasks; an elapsed timeout returns what completed."""
        for handle in handles:
            # Waiting on itself is left to the runtime's cycle detection.
            self._require_owned("wait", handle, allow_self=True)
        return self.runtime.wait(handles, mode=mode, timeout=timeout, waiter_task_id=self.task.id)

    def cancel(self, handle: TaskHandle, reason: str) -> Task:
        """Cancel a descendant task (propagates to its own descendants)."""
        self._require_owned("cancel", handle)
        return self.runtime.cancel_task(handle.task_id, reason)

    def events(self, handle: TaskHandle, after_cursor: int | None = None) -> list[Event]:
        """Events for this task or a descendant, after an optional cursor."""
        self._require_owned("wait", handle, allow_self=True)
        events = self.runtime.event_bus.events_for_task(handle.task_id)
        if after_cursor is None:
            return list(events)
        return [event for event in events if event.cursor > after_cursor]
