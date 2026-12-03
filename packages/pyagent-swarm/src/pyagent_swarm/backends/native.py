"""Native (in-process, trusted-code) backend and structured model driver.

Implements plan §7.4: the structured :class:`ModelDriver` for managed
tool-capable loops, :class:`TextCallableDriver` which preserves the
existing text-only callable (``LLMCallable`` behaviour) and advertises
its narrower capabilities, and :class:`NativeBackend` which dispatches
to a registered Python handler or, failing that, to a model driver.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from pyagent_swarm.context import ChildContext
from pyagent_swarm.contracts import (
    AgentDefinition,
    Capability,
    SwarmError,
    Task,
    TaskAttempt,
)

if TYPE_CHECKING:
    from pyagent_swarm.backends import BackendResult

__all__ = [
    "MockModelDriver",
    "ModelDriver",
    "ModelTurn",
    "NativeBackend",
    "TextCallableDriver",
    "ToolCall",
]

#: Capabilities the native backend can enforce (plan §14.3).
NATIVE_CAPABILITIES: frozenset[Capability] = frozenset(
    {
        Capability.SPAWN_ADMISSION,
        Capability.TOOL_ADMISSION,
        Capability.USAGE_ACCOUNTING,
        Capability.CHECKPOINT_RESUME,
        Capability.COOPERATIVE_CANCEL,
        Capability.EXECUTION_FENCING,
    }
)

#: A handler receives the child context and task and returns a result dict.
Handler = Callable[[ChildContext, Task], dict[str, Any]]

#: A legacy text-only callable: takes message dicts, returns text, and
#: may be synchronous or asynchronous.
TextCallable = Callable[
    [list[dict[str, Any]]], str | Coroutine[Any, Any, str]
]


def _zero_usage() -> dict[str, int]:
    """A usage dict recording no tokens consumed and no price."""
    return {"input_tokens": 0, "output_tokens": 0, "price_minor": 0}


def _messages_text(messages: list[dict[str, Any]]) -> str:
    """Join message contents into the plain text a token estimate reads."""
    parts: list[str] = []
    for message in messages:
        if isinstance(message, dict):
            parts.append(str(message.get("content", "")))
        else:
            parts.append(str(message))
    return "\n".join(parts)


def _normalise_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    """Coerce a driver usage dict to the three canonical integer keys."""
    usage = usage or {}
    return {
        "input_tokens": int(usage.get("input_tokens", 0)),
        "output_tokens": int(usage.get("output_tokens", 0)),
        "price_minor": int(usage.get("price_minor", 0)),
    }


def _driver_state(
    task: Task, definition: AgentDefinition, context: ChildContext | None
) -> dict[str, Any]:
    """Build the single driver step state for a task with no handler.

    The model sees the definition instructions (system) and the child
    task input from its isolated context (user). ``Task`` carries only
    an input digest, so the raw input comes from ``context.task_input``.
    """
    task_input: dict[str, Any] = {}
    if context is not None:
        task_input = dict(getattr(context, "task_input", None) or {})
    if not task_input:
        legacy = getattr(task, "input", None)
        if isinstance(legacy, dict):
            task_input = dict(legacy)
        elif legacy is not None:
            task_input = {"input": str(legacy)}
    messages: list[dict[str, Any]] = []
    instructions = getattr(definition, "instructions", "") or ""
    if instructions:
        messages.append({"role": "system", "content": instructions})
    messages.append(
        {
            "role": "user",
            "content": json.dumps(task_input, sort_keys=True, default=str),
        }
    )
    return {
        "messages": messages,
        "definition": (
            f"{definition.namespace}/{definition.name}@{definition.version}"
        ),
    }


@dataclass(frozen=True)
class ToolCall:
    """One structured tool call requested by a model turn."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    call_id: str = ""


@dataclass
class ModelTurn:
    """One step of a structured model driver (plan §7.4)."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = "stop"
    usage: dict[str, int] = field(default_factory=_zero_usage)


@runtime_checkable
class ModelDriver(Protocol):
    """Structured model driver (plan §7.4)."""

    model: str
    supports_tools: bool

    def step(
        self, state: dict[str, Any], tools: list[str], limits: dict[str, Any]
    ) -> ModelTurn:
        """Run one model step against ``state`` with ``tools`` under ``limits``."""
        ...


class TextCallableDriver:
    """Wraps a legacy text-only callable as a :class:`ModelDriver`.

    The callable takes ``list[dict]`` messages and returns ``str``; it
    may be synchronous or asynchronous. This wrapper preserves that
    behaviour and advertises ``supports_tools = False``: it can never
    emit tool calls, so callers must not offer it tool-capable work.
    """

    model: str
    supports_tools: bool = False

    def __init__(self, callable: TextCallable, model: str = "mock") -> None:
        self._callable = callable
        self.model = model

    def step(
        self, state: dict[str, Any], tools: list[str], limits: dict[str, Any]
    ) -> ModelTurn:
        messages = state.get("messages", []) or []
        text = self._call(messages)
        return ModelTurn(
            text=text,
            tool_calls=[],
            stop_reason="stop",
            usage={
                "input_tokens": len(_messages_text(messages)) // 4,
                "output_tokens": len(text) // 4,
                "price_minor": 0,
            },
        )

    def _call(self, messages: list[dict[str, Any]]) -> str:
        """Invoke the wrapped callable, awaiting it when it is async."""
        if inspect.iscoroutinefunction(self._callable):
            coro = cast("Coroutine[Any, Any, str]", self._callable(messages))
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # No running loop: run the coroutine directly.
                return asyncio.run(coro)
            # Already inside a running loop: run it on a worker thread
            # with its own loop rather than blocking the caller.
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, coro).result()
        result = self._callable(messages)
        return result if isinstance(result, str) else str(result)


class MockModelDriver:
    """Deterministic driver for tests and examples.

    Cycles through ``responses`` in order, never emits tool calls, and
    counts every :meth:`step` in :attr:`call_count`.
    """

    model: str = "mock"
    supports_tools: bool = False

    def __init__(self, responses: list[str] | None = None) -> None:
        self._responses = list(responses) if responses else ["Mock model response."]
        self._index = 0
        self.call_count = 0

    def step(
        self, state: dict[str, Any], tools: list[str], limits: dict[str, Any]
    ) -> ModelTurn:
        response = self._responses[self._index % len(self._responses)]
        self._index += 1
        self.call_count += 1
        messages = state.get("messages", []) or []
        return ModelTurn(
            text=response,
            tool_calls=[],
            stop_reason="stop",
            usage={
                "input_tokens": len(_messages_text(messages)) // 4,
                "output_tokens": len(response) // 4,
                "price_minor": 0,
            },
        )


class NativeBackend:
    """In-process backend: registered handlers first, else a model driver.

    Handlers run as trusted in-process code with cooperative-control
    guarantees (plan §14.3). A handler failure is reported as an
    ``error`` in the result output so the runtime — not the backend —
    marks the attempt FAILED.
    """

    name: str = "native"
    capabilities: frozenset[Capability] = NATIVE_CAPABILITIES

    def __init__(
        self,
        handlers: dict[str, Handler] | ModelDriver | None = None,
        driver: ModelDriver | None = None,
    ) -> None:
        # Tolerate NativeBackend(driver) as a positional shorthand: the
        # runtime constructs the default backend that way.
        if handlers is not None and not isinstance(handlers, dict):
            if driver is not None:
                raise TypeError(
                    "NativeBackend takes handlers dict first, driver second; "
                    "got a non-dict first argument and a driver"
                )
            driver = handlers
            handlers = None
        self._handlers: dict[str, Handler] = {}
        for definition_id, handler in (handlers or {}).items():
            self.register_handler(definition_id, handler)
        self.driver = driver

    def register_handler(self, definition_id: str, handler: Handler) -> None:
        """Register ``handler`` for ``definition_id``.

        ``definition_id`` is ``"namespace/name@version"`` or just
        ``"name@version"``. A namespaced registration also answers to
        the short form, so either lookup finds it.
        """
        self._handlers[definition_id] = handler
        if "/" in definition_id:
            self._handlers[definition_id.split("/", 1)[1]] = handler

    def execute(
        self,
        attempt: TaskAttempt,
        definition: AgentDefinition,
        task: Task,
        context: ChildContext,
    ) -> BackendResult:
        # Imported here: backends/__init__ imports this module.
        from pyagent_swarm.backends import BackendResult

        full_id = f"{definition.namespace}/{definition.name}@{definition.version}"
        short_id = f"{definition.name}@{definition.version}"
        handler = self._handlers.get(full_id)
        if handler is None:
            handler = self._handlers.get(short_id)
        checkpoint_ref = f"ckpt-{getattr(attempt, 'id', 'unknown')}"
        if handler is not None:
            try:
                output = handler(context, task)
            except Exception as exc:
                # Reported in the output; the caller marks the task FAILED.
                return BackendResult(
                    output={"summary": "", "sources": [], "error": str(exc)},
                    usage=_zero_usage(),
                    checkpoint_ref=checkpoint_ref,
                    backend_id=self.name,
                )
            if not isinstance(output, dict):
                raise SwarmError(f"handler for {definition} did not return a dict")
            return BackendResult(
                output=output,
                usage=_zero_usage(),
                checkpoint_ref=checkpoint_ref,
                backend_id=self.name,
            )
        if self.driver is not None:
            turn = self.driver.step(
                _driver_state(task, definition, context),
                list(getattr(definition, "tools", []) or []),
                {},
            )
            return BackendResult(
                output={"summary": turn.text, "sources": []},
                usage=_normalise_usage(turn.usage),
                checkpoint_ref=checkpoint_ref,
                backend_id=self.name,
            )
        raise SwarmError(f"no handler for {definition}")
