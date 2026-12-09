"""Deep Agents backend — governed Deep Agents execution (plan §14).

Implements plan §14 (Deep Agents integration) and the §17 Phase 4
acceptance gate against the pinned SDK ``deepagents==0.7.44``
(``langchain-core==1.8.5``, ``langgraph==1.2.25``), verified live at
build time — see ``examples/deepagents_interop/SPIKE.md`` for the
measured delegation-path results.

What the SDK actually gives this backend (read from the installed
0.7.44 source, not from memory):

- ``create_deep_agent`` builds a LangGraph agent with a default
  filesystem middleware (``read_file`` / ``write_file`` / ``edit_file`` /
  ``ls`` / ``glob`` / ``grep``), a summarisation middleware, and — unless
  disabled — an auto-added ``general-purpose`` synchronous subagent
  exposed through a ``task`` tool (``SubAgentMiddleware``). The
  ``execute`` tool only runs shell commands when the backend implements
  the sandbox protocol; the default ``StateBackend`` keeps files in
  ephemeral LangGraph state, so there is no real-disk or shell access
  by default.
- The default subagent is disabled only through a ``HarnessProfile``
  (``GeneralPurposeSubagentProfile(enabled=False)``) registered for the
  model provider's key — there is no ``create_deep_agent`` argument for
  it. The provider key is derived from the model instance itself
  (``deepagents._models.get_model_provider``), so a subclassed fake
  model reports its own class-derived key.
- Synchronous delegation is the ``task`` tool (``SubAgent`` specs,
  ``mode="isolated"`` by default, ``mode="fork"`` for a fork that
  inherits the parent conversation). A forked subagent *does* receive
  a ``task`` tool, but the SDK's ``_ForkTaskToolMiddleware`` refuses
  recursive delegation at call time; an isolated subagent receives no
  ``task`` tool at all. Either way the SDK offers no governed nesting.
- Asynchronous delegation (``AsyncSubAgent``) needs a remote Agent
  Protocol server reached through the LangGraph SDK (or a local ASGI
  transport behind an async entrypoint). There is no local, offline
  async path, so this backend refuses it outright.
- Checkpointing is LangGraph checkpointing: pass a checkpointer and a
  stable ``thread_id`` and the run resumes from the last step.

Governance the backend adds on top of that (plan §14.1-§14.3):

- The SDK default (``general-purpose`` subagent) is disabled via the
  registered harness profile, and ``task`` / ``execute`` are excluded
  through the same profile, so no ungoverned spawning path survives
  graph assembly. Any caller-supplied synchronous or asynchronous
  subagent spec is refused at construction with
  ``SPAWN_CONTROL_UNSUPPORTED``.
- The only delegation tool the agent sees is ``swarm_spawn``, bound to
  the current Swarm task through a context variable. (A plain
  thread-local does not work: the harness runs tools on worker
  threads, but LangChain copies the caller's context into the tool
  invocation, so a ``ContextVar`` propagates while a thread-local
  does not.) Every call goes
  through the injected :class:`DelegationHandler` — in production the
  host wires it to ``SwarmSession.spawn`` + ``wait`` — so delegation
  passes Swarm admission, permissions, and the run ledger, never
  around them. Without a wired delegate the tool refuses with
  ``SPAWN_CONTROL_UNSUPPORTED`` instead of delegating.
- Filesystem writes are denied by a ``FilesystemPermission`` rule
  (``mode="deny", operations=["write"], paths=["/**"]``). Reads stay
  allowed against the ephemeral ``StateBackend``; nothing the agent
  writes can reach the real disk.
- Model and tool operations are admitted before execution: per-attempt
  caps on model calls and tool calls are enforced while streaming,
  and every ``swarm_spawn`` call is capped to ``max_child_tokens``
  before it reaches the delegate.
- The mapping from local task/attempt IDs to backend thread and
  checkpoint identifiers is persisted twice: in the backend's
  execution record (``execution_record`` / ``reconcile``) and, via the
  ``BackendResult`` the runtime stores, on the ``TaskAttempt`` row
  (``backend_id`` / ``checkpoint_ref``). The thread ID *is* the attempt
  ID, so the mapping is stable across retries.
- Progress, interruption, cancellation, and usage are surfaced as
  typed ``swarm.backend.deepagents.*`` events through the injected
  ``on_event`` callback, whose ``(event_type, run_id, task_id,
  payload)`` signature matches ``EventBus.emit`` — a host passes
  ``runtime.event_bus.emit`` directly.
- Usage is reported exactly once per attempt: the record stores one
  ``receipt_id`` and a repeat ``execute`` for the same attempt returns
  the recorded result without re-running the model, so backend and
  Swarm instrumentation cannot charge the same call twice.
  Provider ``usage_metadata`` is used when the model reports it;
  otherwise tokens are estimated the same way the native driver does
  (characters // 4).
- Completion is reconciled, not re-executed: if the backend finished
  before the control store recorded completion, ``reconcile`` returns
  the recorded outcome from the persisted backend execution ID.
  An interrupted run (cancellation or budget stop) is resumed from
  its checkpoint on the next ``execute`` for the same attempt.

Definitions whose ``backend`` is not ``"deepagents"`` are forwarded to
an injected native backend, so one runtime can run native → Deep
Agents → native recursion under a single run ledger (see
``examples/deepagents_interop/run_example.py``).
"""

from __future__ import annotations

import contextlib
import contextvars
import importlib.metadata
import json
import re
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pyagent_swarm.contracts import (
    DEEPAGENTS_NOT_INSTALLED,
    SPAWN_CONTROL_UNSUPPORTED,
    USAGE_ACCOUNTING_UNSUPPORTED,
    AdmissionError,
    AgentDefinition,
    Capability,
    SwarmError,
    Task,
    TaskAttempt,
    UnsupportedCapabilityError,
)

if TYPE_CHECKING:
    from pyagent_swarm.backends import BackendResult
    from pyagent_swarm.backends.native import NativeBackend
    from pyagent_swarm.context import ChildContext

__all__ = [
    "DEEPAGENTS_CAPABILITIES",
    "PINNED_DEEPAGENTS_VERSION",
    "SUPPORTED_VERSION_RANGE",
    "DeepAgentsBackend",
    "DelegationHandler",
    "spike_notes",
]

#: The exact Deep Agents release this backend was built and tested
#: against (PyPI re-checked 2026-12-02: 0.7.44, released Dec 1, 2026,
#: is still the latest release). Any other installed version refuses
#: execution — see :func:`DeepAgentsBackend.check`.
PINNED_DEEPAGENTS_VERSION = "0.7.44"

#: Supported version range for the ``deepagents`` extra.
SUPPORTED_VERSION_RANGE = "==0.7.44"

#: Capabilities this backend can enforce (plan §14.3). Worker
#: termination is not claimed: in-process execution is cooperative,
#: so termination is the deployment's job, not the backend's.
DEEPAGENTS_CAPABILITIES: frozenset[Capability] = frozenset(
    {
        Capability.SPAWN_ADMISSION,
        Capability.TOOL_ADMISSION,
        Capability.USAGE_ACCOUNTING,
        Capability.CHECKPOINT_RESUME,
        Capability.COOPERATIVE_CANCEL,
        Capability.EXECUTION_FENCING,
    }
)

#: The only delegation tool the agent may call.
_SPAWN_TOOL_NAME = "swarm_spawn"

#: SDK tools that must never reach the model, excluded through the
#: harness profile as defence in depth behind disabling the default
#: subagent (``task``) and the absent sandbox (``execute``).
_EXCLUDED_TOOLS: frozenset[str] = frozenset({"execute", "task"})

#: Default per-attempt operation caps (the Swarm ledger remains the
#: authoritative budget; these stop a runaway agent loop early).
_DEFAULT_MAX_MODEL_CALLS = 50
_DEFAULT_MAX_TOOL_CALLS = 25
_DEFAULT_MAX_CHILD_TOKENS = 5000

_URL_RE = re.compile(r"https?://[^\s)\"'<>]+")

#: Execution state of the attempt currently running on this thread's
#: context. Set by :meth:`DeepAgentsBackend.execute`, read by the
#: ``swarm_spawn`` tool, which the harness invokes on a worker thread
#: with a copy of this context (see the module docstring). The dict is
#: mutated in place, so counters the tool updates are visible to the
#: executing thread. One entry per thread context — concurrent
#: executions on different runtime worker threads never share state.
_CURRENT_EXECUTION: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "pyagent_swarm_deepagents_current", default=None
)


@dataclass
class DeepAgentsExecutionRecord:
    """One backend execution, keyed by the Swarm attempt ID.

    This is the persisted mapping from local task/attempt IDs to
    backend thread/run/checkpoint identifiers (plan §14.1). ``status``
    is ``running`` while the graph streams, then ``completed``,
    ``interrupted`` (cancelled or budget-stopped mid-run, resumable
    from the checkpoint), or ``failed``.
    """

    attempt_id: str
    task_id: str
    run_id: str
    thread_id: str
    checkpoint_ref: str
    status: str
    usage: dict[str, int] = field(default_factory=dict)
    receipt_id: str = ""
    model_calls: int = 0
    tool_calls: int = 0
    output_summary: str = ""
    sources: list[str] = field(default_factory=list)
    error: str | None = None


@runtime_checkable
class DelegationHandler(Protocol):
    """Host wiring that turns a ``swarm_spawn`` call into a Swarm child.

    The host binds this to ``SwarmSession.spawn`` + ``wait`` (see
    ``examples/deepagents_interop/run_example.py``): the delegate
    resolves ``definition_id`` against the runtime's definitions,
    spawns through the single admission path, waits for the child,
    and returns the child's result dict. Admission failures
    (``AdmissionError`` / ``BudgetError``) propagate so the tool can
    report the refusal to the model instead of crashing the agent.
    """

    def __call__(
        self,
        *,
        parent_task_id: str,
        definition_id: str,
        task_input: dict[str, Any],
        limits: dict[str, Any],
        idempotency_key: str | None,
    ) -> dict[str, Any]: ...


def _zero_usage() -> dict[str, int]:
    """A usage dict recording no tokens consumed and no price."""
    return {"input_tokens": 0, "output_tokens": 0, "price_minor": 0}


def _message_text(message: Any) -> str:
    """Best-effort plain text of one LangChain message."""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return str(content or "")


def _is_ai_message(message: Any) -> bool:
    return type(message).__name__ == "AIMessage"


def _is_tool_message(message: Any) -> bool:
    return type(message).__name__ == "ToolMessage"


def _usage_from_messages(messages: list[Any]) -> dict[str, int]:
    """Usage for one run, from provider metadata when present.

    Provider ``usage_metadata`` (``input_tokens`` /
    ``output_tokens``) is summed across AI messages when the model
    reports it. Otherwise tokens are estimated the same way the
    native driver does: characters // 4, human/tool text as input,
    AI text as output. ``price_minor`` is always 0: no pricing is
    configured for this backend.
    """
    input_tokens = 0
    output_tokens = 0
    provider_reported = False
    for message in messages:
        if not _is_ai_message(message):
            continue
        meta = getattr(message, "usage_metadata", None)
        if isinstance(meta, dict):
            in_tokens = meta.get("input_tokens")
            out_tokens = meta.get("output_tokens")
            if isinstance(in_tokens, int) and isinstance(out_tokens, int):
                provider_reported = True
                input_tokens += in_tokens
                output_tokens += out_tokens
    if provider_reported:
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "price_minor": 0,
        }
    in_chars = 0
    out_chars = 0
    for message in messages:
        text = _message_text(message)
        if _is_ai_message(message):
            out_chars += len(text)
        else:
            in_chars += len(text)
    return {
        "input_tokens": in_chars // 4,
        "output_tokens": out_chars // 4,
        "price_minor": 0,
    }


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _checkpointer_for(checkpointer: Any) -> Any:
    """Return the caller's checkpointer, else an in-memory one."""
    if checkpointer is not None:
        return checkpointer
    from langgraph.checkpoint.memory import MemorySaver

    return MemorySaver()


def _load_sdk_version() -> str | None:
    """Installed ``deepagents`` version, or ``None`` when absent."""
    try:
        return importlib.metadata.version("deepagents")
    except importlib.metadata.PackageNotFoundError:
        return None


def _profile_key_for_model(model: Any) -> str | None:
    """Harness-profile key for ``model`` — the key the SDK looks up.

    A string spec is its own key. For a model instance the SDK
    derives the provider from the instance's class name, so the key
    must be derived from the same instance (a subclassed fake model
    reports its own class-derived key — registering under the base
    class name would silently miss).
    """
    if isinstance(model, str):
        return model
    provider: str | None = None
    try:
        from deepagents._models import get_model_provider

        provider = get_model_provider(model)
    except Exception:
        provider = None
    if isinstance(provider, str) and provider:
        return provider
    provider = getattr(model, "model_provider", None)
    if isinstance(provider, str) and provider:
        return provider
    llm_type = getattr(model, "_llm_type", None)
    if isinstance(llm_type, str) and llm_type:
        return llm_type
    return None


def spike_notes() -> list[str]:
    """The five delegation cases the Phase 0 Deep Agents spike covers.

    From plan §14/§17. Measured results for each case against
    ``deepagents==0.7.44`` are recorded in
    ``examples/deepagents_interop/SPIKE.md``.
    """
    return [
        (
            "default: the SDK's default delegation path, which must be "
            "disabled or admitted before any execution"
        ),
        (
            "custom: a custom delegation configuration, admitted only when "
            "its spawn path is controlled"
        ),
        "synchronous: synchronous subagent middleware delegation",
        (
            "asynchronous: asynchronous subagent delegation (a separate "
            "execution path from synchronous delegation)"
        ),
        (
            "nested: nested delegation — a subagent spawning its own "
            "subagents, each admitted in turn"
        ),
    ]


class DeepAgentsBackend:
    """Governed Deep Agents backend (plan §14, §17 Phase 4).

    Builds one LangGraph deep agent per agent definition, with the
    SDK's default subagent disabled, ``task`` / ``execute`` excluded,
    filesystem writes denied, and a single governed delegation tool
    (``swarm_spawn``) bound to the current Swarm task. See the module
    docstring for the full control story.
    """

    name: str = "deepagents"
    capabilities: frozenset[Capability] = DEEPAGENTS_CAPABILITIES

    def __init__(
        self,
        model: Any | None = None,
        *,
        delegate: DelegationHandler | None = None,
        native_backend: NativeBackend | None = None,
        on_event: Any | None = None,
        is_cancelled: Any | None = None,
        tools: list[Any] | None = None,
        max_model_calls: int = _DEFAULT_MAX_MODEL_CALLS,
        max_tool_calls: int = _DEFAULT_MAX_TOOL_CALLS,
        max_child_tokens: int = _DEFAULT_MAX_CHILD_TOKENS,
        subagents: Any | None = None,
        async_subagents: Any | None = None,
        checkpointer: Any | None = None,
        permissions: list[Any] | None = None,
    ) -> None:
        if model is None:
            raise SwarmError(
                "DeepAgentsBackend requires a chat model: pass a "
                "langchain_core BaseChatModel instance (or a model spec "
                "string such as 'openai:gpt-5.4')"
            )
        if subagents:
            raise UnsupportedCapabilityError(
                diagnostic_code=SPAWN_CONTROL_UNSUPPORTED,
                capability="spawn_admission",
                message=(
                    "caller-supplied synchronous subagents are refused: "
                    "their `task` tool would spawn outside Swarm admission. "
                    "Delegation goes through the governed `swarm_spawn` "
                    "tool only."
                ),
            )
        if async_subagents:
            raise UnsupportedCapabilityError(
                diagnostic_code=SPAWN_CONTROL_UNSUPPORTED,
                capability="spawn_admission",
                message=(
                    "asynchronous subagents are refused: AsyncSubAgent "
                    "needs a remote Agent Protocol server (LangGraph SDK) "
                    "and cannot be admitted by the Swarm in this profile."
                ),
            )
        installed = _load_sdk_version()
        if installed is None:
            raise UnsupportedCapabilityError(
                diagnostic_code=DEEPAGENTS_NOT_INSTALLED,
                capability="spawn_admission",
                message=(
                    "deepagents is not installed: install "
                    f"pyagent-swarm[deepagents] (deepagents"
                    f"{SUPPORTED_VERSION_RANGE}) to use this backend."
                ),
            )
        if installed != PINNED_DEEPAGENTS_VERSION:
            raise UnsupportedCapabilityError(
                diagnostic_code=SPAWN_CONTROL_UNSUPPORTED,
                capability="spawn_admission",
                message=(
                    f"unsupported deepagents version {installed}: this "
                    "backend is pinned to "
                    f"deepagents=={PINNED_DEEPAGENTS_VERSION} and refuses "
                    "any other version until its delegation controls are "
                    "re-verified (plan §14.1)."
                ),
            )
        if max_model_calls < 1 or max_tool_calls < 0 or max_child_tokens < 1:
            raise SwarmError(
                "max_model_calls and max_child_tokens must be >= 1 and max_tool_calls >= 0"
            )
        self._model = model
        self.delegate = delegate
        self.on_event = on_event
        self.is_cancelled = is_cancelled
        self.max_model_calls = max_model_calls
        self.max_tool_calls = max_tool_calls
        self.max_child_tokens = max_child_tokens
        self._extra_tools: list[Any] = list(tools or [])
        self._checkpointer = _checkpointer_for(checkpointer)
        self._permissions = (
            list(permissions) if permissions is not None else self._default_permissions()
        )
        self._native_backend: NativeBackend | None = native_backend
        self._agents: dict[str, Any] = {}
        self._records: dict[str, DeepAgentsExecutionRecord] = {}
        self._records_lock = threading.RLock()
        self._spawn_tool = self._build_spawn_tool()
        self._register_governance_profile()

    # -- construction --------------------------------------------------

    @staticmethod
    def _default_permissions() -> list[Any]:
        """Deny every filesystem write (plan §14.3 tool admission).

        Reads stay allowed against the ephemeral ``StateBackend``;
        writes can never reach the real disk through this backend.
        """
        from deepagents.middleware.filesystem import FilesystemPermission

        return [FilesystemPermission(mode="deny", operations=["write"], paths=["/**"])]

    def _register_governance_profile(self) -> None:
        """Register the harness profile that disables default delegation.

        The SDK auto-adds a ``general-purpose`` subagent unless the
        active harness profile disables it, and the profile is the
        only supported switch. The key is derived from the model
        instance itself, so the registration always matches the
        lookup ``create_deep_agent`` performs for this model.
        Registration merges with any existing profile for the key.
        """
        from deepagents import (
            GeneralPurposeSubagentProfile,
            HarnessProfile,
            register_harness_profile,
        )

        key = _profile_key_for_model(self._model)
        if key is None:
            raise UnsupportedCapabilityError(
                diagnostic_code=SPAWN_CONTROL_UNSUPPORTED,
                capability="spawn_admission",
                message=(
                    "cannot determine the harness-profile key for this "
                    "model, so the SDK default subagent cannot be "
                    "disabled; refusing execution rather than running "
                    "with an ungoverned delegation path."
                ),
            )
        register_harness_profile(
            key,
            HarnessProfile(
                general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
                excluded_tools=frozenset(_EXCLUDED_TOOLS),
            ),
        )

    def _build_spawn_tool(self) -> Any:
        """Build the governed ``swarm_spawn`` tool (plan §14.1)."""
        from langchain_core.tools import StructuredTool

        return StructuredTool.from_function(
            func=self._swarm_spawn,
            name=_SPAWN_TOOL_NAME,
            description=(
                "Delegate one task to a governed Swarm child agent. "
                "The child is admitted through Swarm admission, "
                "permissions, and budget controls before it runs. "
                "Returns the child's result as JSON "
                '({"summary": ..., "sources": [...]}).'
            ),
        )

    @classmethod
    def check(cls) -> dict[str, Any]:
        """Report Deep Agents availability without attempting execution."""
        installed = _load_sdk_version()
        if installed is None:
            return {
                "installed": False,
                "version": None,
                "supported_range": SUPPORTED_VERSION_RANGE,
                "diagnostic": DEEPAGENTS_NOT_INSTALLED,
            }
        if installed != PINNED_DEEPAGENTS_VERSION:
            return {
                "installed": True,
                "version": installed,
                "supported_range": SUPPORTED_VERSION_RANGE,
                "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
            }
        return {
            "installed": True,
            "version": installed,
            "supported_range": SUPPORTED_VERSION_RANGE,
            "diagnostic": None,
        }

    # -- native fallback / handler registration -------------------------

    def _native(self) -> NativeBackend:
        """Native backend for non-deepagents definitions, created lazily."""
        if self._native_backend is None:
            from pyagent_swarm.backends.native import NativeBackend

            self._native_backend = NativeBackend()
        return self._native_backend

    def register_handler(self, definition_id: str, handler: Any) -> None:
        """Register a native handler, as ``SwarmRuntime`` expects.

        Handlers belong to the native fallback: the runtime registers
        them on whichever backend it holds, and this backend forwards
        them so mixed-backend runtimes keep working.
        """
        self._native().register_handler(definition_id, handler)

    # -- governed delegation tool ----------------------------------------

    def _swarm_spawn(
        self,
        definition: str,
        task_input: dict[str, Any],
        max_tokens: int = 5000,
        idempotency_key: str | None = None,
    ) -> str:
        """Delegate through Swarm admission; never around it.

        Runs as the ``swarm_spawn`` tool inside the agent loop. The
        current task comes from the context variable set by
        :meth:`execute`. Refusals are returned as JSON the model can
        read — raising here would abort the whole agent run instead
        of letting it continue without the child.
        """
        state = _CURRENT_EXECUTION.get()
        if state is None:
            return json.dumps(
                {
                    "error": "swarm_spawn called outside a Swarm task execution",
                    "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
                },
                sort_keys=True,
            )
        current = state["task"]
        if current is None:
            return json.dumps(
                {
                    "error": "swarm_spawn called outside a Swarm task execution",
                    "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
                },
                sort_keys=True,
            )
        if self.delegate is None:
            return json.dumps(
                {
                    "error": (
                        "no delegation handler is wired for this backend: "
                        "delegation cannot be admitted"
                    ),
                    "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
                },
                sort_keys=True,
            )
        if max_tokens is None or int(max_tokens) < 1:
            return json.dumps(
                {
                    "error": "max_tokens must be a positive integer",
                    "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
                },
                sort_keys=True,
            )
        capped_tokens = min(int(max_tokens), self.max_child_tokens)
        tool_calls = int(state["tool_calls"]) + 1
        state["tool_calls"] = tool_calls
        if tool_calls > self.max_tool_calls:
            return json.dumps(
                {
                    "error": (
                        "tool call budget exceeded: this attempt allows at "
                        f"most {self.max_tool_calls} tool calls"
                    ),
                    "diagnostic": USAGE_ACCOUNTING_UNSUPPORTED,
                },
                sort_keys=True,
            )
        try:
            result = self.delegate(
                parent_task_id=current.id,
                definition_id=definition,
                task_input=dict(task_input or {}),
                limits={"max_tokens": capped_tokens},
                idempotency_key=idempotency_key,
            )
        except (AdmissionError, UnsupportedCapabilityError) as exc:
            diagnostic = getattr(exc, "diagnostic_code", None)
            if diagnostic is None and isinstance(exc, AdmissionError):
                diagnostic = SPAWN_CONTROL_UNSUPPORTED
            return json.dumps(
                {
                    "error": str(exc),
                    "diagnostic": diagnostic or SPAWN_CONTROL_UNSUPPORTED,
                },
                sort_keys=True,
            )
        except Exception as exc:  # delegate failure is a refusal, not a crash
            return json.dumps(
                {
                    "error": f"delegation failed: {exc}",
                    "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
                },
                sort_keys=True,
            )
        if not isinstance(result, dict):
            return json.dumps(
                {
                    "error": "delegation handler did not return a result dict",
                    "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
                },
                sort_keys=True,
            )
        sources = result.get("sources")
        if isinstance(sources, list):
            state["child_sources"].extend(str(s) for s in sources)
        child_ids = state["child_task_ids"]
        child_task_id = result.get("task_id")
        if isinstance(child_task_id, str) and child_task_id:
            child_ids.append(child_task_id)
        self._emit(
            "swarm.backend.deepagents.delegated",
            current.run_id,
            current.id,
            {
                "definition_id": definition,
                "max_tokens": capped_tokens,
                "child_task_id": child_task_id,
            },
        )
        return json.dumps(result, sort_keys=True, default=str)

    # -- execution -------------------------------------------------------

    def execute(
        self,
        attempt: TaskAttempt,
        definition: AgentDefinition,
        task: Task,
        context: ChildContext,
    ) -> BackendResult:
        """Execute one attempt; see the module docstring.

        Non-deepagents definitions are forwarded to the native
        fallback. A repeat ``execute`` for a completed attempt returns
        the recorded result without re-running the model (usage
        deduplication + reconciliation, plan §14.2); an interrupted
        attempt resumes from its checkpoint.
        """
        from pyagent_swarm.backends import BackendResult

        if getattr(definition, "backend", "deepagents") != "deepagents":
            return self._native().execute(attempt, definition, task, context)
        with self._records_lock:
            record = self._records.get(attempt.id)
        is_resume = False
        if record is not None:
            if record.status == "completed":
                return BackendResult(
                    output={
                        "summary": record.output_summary,
                        "sources": list(record.sources),
                    },
                    usage=dict(record.usage),
                    checkpoint_ref=record.checkpoint_ref,
                    backend_id=self.name,
                )
            if record.status == "running":
                raise SwarmError(f"attempt {attempt.id} is already executing in this backend")
            # Interrupted run: resume from the checkpoint.
            is_resume = True
            with self._records_lock:
                record.status = "running"
        thread_id = attempt.id
        checkpoint_ref = f"deepagents-thread:{thread_id}"
        run_id = getattr(task, "run_id", "")
        receipt_id = f"rcpt-da-{attempt.id}"
        if record is None:
            record = DeepAgentsExecutionRecord(
                attempt_id=attempt.id,
                task_id=task.id,
                run_id=run_id,
                thread_id=thread_id,
                checkpoint_ref=checkpoint_ref,
                status="running",
                usage=_zero_usage(),
                receipt_id=receipt_id,
            )
            with self._records_lock:
                self._records[attempt.id] = record
        self._emit(
            "swarm.backend.deepagents.started",
            run_id,
            task.id,
            {
                "attempt_id": attempt.id,
                "thread_id": thread_id,
                "checkpoint_ref": checkpoint_ref,
                "resumed": is_resume,
            },
        )
        agent = self._agent_for(definition)
        execution_state: dict[str, Any] = {
            "task": task,
            "attempt": attempt,
            "definition": definition,
            "tool_calls": 0,
            # On resume, re-seed sources gathered before the
            # interruption so they are not lost or re-fetched.
            "child_sources": list(record.sources) if is_resume else [],
            "child_task_ids": [],
        }
        token = _CURRENT_EXECUTION.set(execution_state)
        try:
            result = self._run_agent(
                agent, record, task, context, execution_state, resumed=is_resume
            )
        finally:
            _CURRENT_EXECUTION.reset(token)
        return result

    def _agent_for(self, definition: AgentDefinition) -> Any:
        """Build (once per definition) the governed deep agent."""
        from deepagents import create_deep_agent

        definition_id = f"{definition.namespace}/{definition.name}@{definition.version}"
        agent = self._agents.get(definition_id)
        if agent is not None:
            return agent
        agent = create_deep_agent(
            model=self._model,
            tools=[self._spawn_tool, *_declared_tools(self._extra_tools, definition)],
            system_prompt=getattr(definition, "instructions", "") or "",
            subagents=[],
            permissions=self._permissions,
            checkpointer=self._checkpointer,
        )
        self._agents[definition_id] = agent
        return agent

    def _run_agent(
        self,
        agent: Any,
        record: DeepAgentsExecutionRecord,
        task: Task,
        context: ChildContext,
        execution_state: dict[str, Any],
        *,
        resumed: bool,
    ) -> BackendResult:
        """Stream one agent run to completion, interruption, or refusal."""
        from pyagent_swarm.backends import BackendResult

        task_input = dict(getattr(context, "task_input", None) or {})
        if not task_input:
            legacy = getattr(task, "input", None)
            if isinstance(legacy, dict):
                task_input = dict(legacy)
            elif legacy is not None:
                task_input = {"input": str(legacy)}
        config = {"configurable": {"thread_id": record.thread_id}}
        if resumed:
            # Continue from the checkpoint; do not re-append the input.
            graph_input = None
        else:
            graph_input = {"messages": [self._initial_message(task_input, context)]}
        state: dict[str, Any] = {}
        model_calls = record.model_calls
        tool_calls = record.tool_calls
        cancelled = False
        budget_error: str | None = None
        if self._cancel_requested(task.id):
            cancelled = True
        stream = None
        try:
            if not cancelled:
                stream = agent.stream(graph_input, config=config, stream_mode="values")
                for state in stream:
                    messages = list(state.get("messages", []) or [])
                    model_calls = sum(1 for m in messages if _is_ai_message(m))
                    tool_calls = max(
                        tool_calls,
                        sum(1 for m in messages if _is_tool_message(m)),
                    )
                    self._emit(
                        "swarm.backend.deepagents.progress",
                        record.run_id,
                        record.task_id,
                        {
                            "attempt_id": record.attempt_id,
                            "model_calls": model_calls,
                            "tool_calls": tool_calls,
                            "messages": len(messages),
                        },
                    )
                    if model_calls > self.max_model_calls:
                        budget_error = (
                            "model call budget exceeded: this attempt "
                            f"allows at most {self.max_model_calls} model calls"
                        )
                        break
                    if tool_calls > self.max_tool_calls:
                        budget_error = (
                            "tool call budget exceeded: this attempt allows "
                            f"at most {self.max_tool_calls} tool calls"
                        )
                        break
                    if self._cancel_requested(task.id):
                        cancelled = True
                        break
        finally:
            if stream is not None:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
        messages = list(state.get("messages", []) or []) if state else []
        usage = _usage_from_messages(messages)
        child_sources = list(execution_state["child_sources"])
        if cancelled:
            error = "cancelled"
            status = "interrupted"
            summary = ""
            # Keep sources gathered before the interruption: the child
            # work already happened and must not be re-spawned on resume.
            sources = _dedupe_preserve_order(child_sources)
            self._emit(
                "swarm.backend.deepagents.cancelled",
                record.run_id,
                record.task_id,
                {"attempt_id": record.attempt_id, "usage": usage},
            )
        elif budget_error is not None:
            error = budget_error
            status = "interrupted"
            summary = ""
            sources = _dedupe_preserve_order(child_sources)
            self._emit(
                "swarm.backend.deepagents.interrupted",
                record.run_id,
                record.task_id,
                {
                    "attempt_id": record.attempt_id,
                    "reason": budget_error,
                    "usage": usage,
                },
            )
        else:
            error = None
            status = "completed"
            summary = self._final_text(messages)
            sources = _dedupe_preserve_order([*child_sources, *_urls_in_text(summary)])
        with self._records_lock:
            record.status = status
            record.usage = dict(usage)
            record.model_calls = model_calls
            record.tool_calls = tool_calls
            record.output_summary = summary
            record.sources = sources
            record.error = error
        self._emit(
            "swarm.backend.deepagents.usage",
            record.run_id,
            record.task_id,
            {
                "attempt_id": record.attempt_id,
                "receipt_id": record.receipt_id,
                "usage": usage,
                "model_calls": model_calls,
                "tool_calls": tool_calls,
            },
        )
        self._emit(
            "swarm.backend.deepagents.completed",
            record.run_id,
            record.task_id,
            {
                "attempt_id": record.attempt_id,
                "checkpoint_ref": record.checkpoint_ref,
                "status": status,
                "error": error,
            },
        )
        output: dict[str, Any] = {"summary": summary, "sources": sources}
        if error is not None:
            output["error"] = error
        return BackendResult(
            output=output,
            usage=dict(usage),
            checkpoint_ref=record.checkpoint_ref,
            backend_id=self.name,
        )

    def _initial_message(self, task_input: dict[str, Any], context: ChildContext) -> Any:
        """The human message that starts the agent run."""
        from langchain_core.messages import HumanMessage

        parts = [json.dumps(task_input, sort_keys=True, default=str)]
        evidence = list(getattr(context, "evidence", None) or [])
        if evidence:
            lines = []
            for item in evidence:
                lines.append(f"- [{item.source}] {item.content}")
            parts.append("Evidence:\n" + "\n".join(lines))
        constraints = list(getattr(context, "constraints", None) or [])
        if constraints:
            parts.append("Constraints:\n" + "\n".join(f"- {c}" for c in constraints))
        return HumanMessage(content="\n\n".join(parts))

    @staticmethod
    def _final_text(messages: list[Any]) -> str:
        """Text of the last AI message with content, else ''."""
        for message in reversed(messages):
            if _is_ai_message(message):
                text = _message_text(message).strip()
                if text:
                    return text
        for message in reversed(messages):
            text = _message_text(message).strip()
            if text:
                return text
        return ""

    def _cancel_requested(self, task_id: str) -> bool:
        """True when the host reports this task cancelled (plan §14.3)."""
        if self.is_cancelled is None:
            return False
        try:
            return bool(self.is_cancelled(task_id))
        except Exception:
            return False

    # -- reconciliation --------------------------------------------------

    def execution_record(self, attempt_id: str) -> dict[str, Any] | None:
        """The persisted execution record for ``attempt_id``, if any.

        The record carries the task/attempt → thread/checkpoint
        mapping, usage, and the single usage receipt ID. It lives
        outside the model conversation history, so it survives
        context compaction (plan §12, §17 Phase 4 gate).
        """
        with self._records_lock:
            record = self._records.get(attempt_id)
        if record is None:
            return None
        return {
            "attempt_id": record.attempt_id,
            "task_id": record.task_id,
            "run_id": record.run_id,
            "thread_id": record.thread_id,
            "checkpoint_ref": record.checkpoint_ref,
            "status": record.status,
            "usage": dict(record.usage),
            "receipt_id": record.receipt_id,
            "model_calls": record.model_calls,
            "tool_calls": record.tool_calls,
            "output_summary": record.output_summary,
            "error": record.error,
            "sources": list(record.sources),
        }

    def reconcile(self, attempt_id: str) -> BackendResult | None:
        """Return the recorded outcome for a finished attempt, if any.

        If the backend finished before the control store recorded
        completion, this reconciles from the persisted backend
        execution ID instead of launching another execution (plan
        §14.2). Returns ``None`` when there is no finished execution
        to reconcile — an interrupted attempt is resumed by calling
        :meth:`execute` again for the same attempt.
        """
        from pyagent_swarm.backends import BackendResult

        with self._records_lock:
            record = self._records.get(attempt_id)
        if record is None or record.status != "completed":
            return None
        return BackendResult(
            output={
                "summary": record.output_summary,
                "sources": list(record.sources),
            },
            usage=dict(record.usage),
            checkpoint_ref=record.checkpoint_ref,
            backend_id=self.name,
        )

    # -- helpers ---------------------------------------------------------

    def _emit(self, event_type: str, run_id: str, task_id: str, payload: dict[str, Any]) -> None:
        """Emit a typed event; never fail execution for telemetry."""
        if self.on_event is None:
            return
        with contextlib.suppress(Exception):
            self.on_event(event_type, run_id, task_id, dict(payload))


def _tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        return str(tool.get("name", ""))
    return str(getattr(tool, "name", None) or getattr(tool, "__name__", ""))


def _declared_tools(tools: list[Any], definition: AgentDefinition) -> list[Any]:
    """The backend tools this definition declares; admission checked only those."""
    declared = set(definition.tools)
    return [tool for tool in tools if _tool_name(tool) in declared]


def _urls_in_text(text: str) -> list[str]:
    """URLs mentioned in ``text``, in order of appearance."""
    return _dedupe_preserve_order(_URL_RE.findall(text or ""))
