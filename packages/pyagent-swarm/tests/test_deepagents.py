"""Tests for the governed DeepAgentsBackend (plan §14, §17 Phase 4).

All tests run offline with a deterministic fake chat model — no API
keys, no network. The fake model is a thin subclass of
``FakeMessagesListChatModel`` that tolerates ``bind_tools`` (the stock
fake raises ``NotImplementedError`` there; canned replies already carry
their tool calls, so binding is a no-op). Requires the
``pyagent-swarm[deepagents]`` extra; the whole module skips when
``deepagents`` is not installed.
"""

import pytest

deepagents = pytest.importorskip("deepagents")

from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    FakeMessagesListChatModel,
)
from langchain_core.messages import AIMessage  # noqa: E402

from pyagent_swarm.backends import (  # noqa: E402
    AgentBackend,
    BackendResult,
    DeepAgentsBackend,
)
from pyagent_swarm.backends.deepagents import spike_notes  # noqa: E402
from pyagent_swarm.backends.native import NativeBackend  # noqa: E402
from pyagent_swarm.context import ChildContext  # noqa: E402
from pyagent_swarm.contracts import (  # noqa: E402
    DEEPAGENTS_NOT_INSTALLED,
    SPAWN_CONTROL_UNSUPPORTED,
    AdmissionError,
    AgentDefinition,
    BudgetError,
    Capability,
    ChildLimits,
    RunLimits,
    SwarmError,
    Task,
    TaskAttempt,
    TaskSpec,
    TaskState,
    UnsupportedCapabilityError,
)
from pyagent_swarm.runtime import SwarmRuntime  # noqa: E402


class BindableFakeChatModel(FakeMessagesListChatModel):
    """FakeMessagesListChatModel that tolerates bind_tools.

    The stock fake raises ``NotImplementedError`` from ``bind_tools``,
    which the Deep Agents harness calls on every model step. Canned
    replies already carry their tool calls, so binding returns the
    model unchanged. The class name matters: the backend derives the
    harness-profile key from it (see ``_profile_key_for_model``).
    """

    def bind_tools(self, tools, **kwargs):  # type: ignore[no-untyped-def]
        return self


def _definition(
    name: str = "researcher",
    namespace: str = "swarm",
    version: str = "1.0.0",
    backend: str = "deepagents",
) -> AgentDefinition:
    return AgentDefinition.create(
        namespace=namespace,
        name=name,
        version=version,
        backend=backend,
        instructions="Research the question and cite sources.",
        tools=(),
        protocols=("research-report/v1",),
    )


def _attempt(attempt_id: str = "attempt-1") -> TaskAttempt:
    return TaskAttempt(id=attempt_id, task_id="task-1")


def _task(task_id: str = "task-1") -> Task:
    return Task(
        id=task_id, run_id="run-1", definition="swarm/researcher@1.0.0"
    )


def _context(task_id: str = "task-1") -> ChildContext:
    return ChildContext(
        task_id=task_id,
        tenant="tenant-1",
        task_input={"question": "What is recursion?"},
    )


def _tool_call(
    call_id: str, definition: str = "swarm/leaf@1.0.0", question: str = "q?"
) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "swarm_spawn",
                "args": {
                    "definition": definition,
                    "task_input": {"question": question},
                    "max_tokens": 1000,
                },
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )


def _final(text: str) -> AIMessage:
    return AIMessage(content=text)


# ---------------------------------------------------------------------------
# Construction, version pin, and refusal of ungovernable configuration
# ---------------------------------------------------------------------------


def test_backend_conforms_to_agent_backend_protocol() -> None:
    backend = DeepAgentsBackend(BindableFakeChatModel(responses=[_final("hi")]))
    assert backend.name == "deepagents"
    assert isinstance(backend, AgentBackend)
    assert backend.capabilities == frozenset(
        {
            Capability.SPAWN_ADMISSION,
            Capability.TOOL_ADMISSION,
            Capability.USAGE_ACCOUNTING,
            Capability.CHECKPOINT_RESUME,
            Capability.COOPERATIVE_CANCEL,
            Capability.EXECUTION_FENCING,
        }
    )


def test_check_reports_installed_pinned_version() -> None:
    assert deepagents.__version__ == "0.7.44"
    assert DeepAgentsBackend.check() == {
        "installed": True,
        "version": "0.7.44",
        "supported_range": "==0.7.44",
        "diagnostic": None,
    }


def test_wrong_version_refuses_with_stable_diagnostic(monkeypatch) -> None:
    import pyagent_swarm.backends.deepagents as module

    monkeypatch.setattr(
        module, "_load_sdk_version", lambda: "0.7.43"
    )
    assert DeepAgentsBackend.check()["diagnostic"] == SPAWN_CONTROL_UNSUPPORTED
    assert DeepAgentsBackend.check()["version"] == "0.7.43"
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        DeepAgentsBackend(BindableFakeChatModel(responses=[]))
    assert excinfo.value.diagnostic_code == SPAWN_CONTROL_UNSUPPORTED
    assert "0.7.43" in str(excinfo.value)


def test_missing_sdk_refuses_with_not_installed(monkeypatch) -> None:
    import pyagent_swarm.backends.deepagents as module

    monkeypatch.setattr(module, "_load_sdk_version", lambda: None)
    assert DeepAgentsBackend.check()["diagnostic"] == DEEPAGENTS_NOT_INSTALLED
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        DeepAgentsBackend(BindableFakeChatModel(responses=[]))
    assert excinfo.value.diagnostic_code == DEEPAGENTS_NOT_INSTALLED


def test_init_without_model_raises() -> None:
    with pytest.raises(SwarmError, match="requires a chat model"):
        DeepAgentsBackend(None)


def test_init_with_subagents_refused() -> None:
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        DeepAgentsBackend(
            BindableFakeChatModel(responses=[]),
            subagents=[
                {
                    "name": "helper",
                    "description": "helps",
                    "system_prompt": "help",
                }
            ],
        )
    assert excinfo.value.diagnostic_code == SPAWN_CONTROL_UNSUPPORTED


def test_init_with_async_subagents_refused() -> None:
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        DeepAgentsBackend(
            BindableFakeChatModel(responses=[]),
            async_subagents=[
                {
                    "name": "remote",
                    "description": "remote worker",
                    "graph_id": "remote-graph",
                    "url": "http://example.invalid",
                }
            ],
        )
    assert excinfo.value.diagnostic_code == SPAWN_CONTROL_UNSUPPORTED


def test_init_with_invalid_caps_raises() -> None:
    with pytest.raises(SwarmError):
        DeepAgentsBackend(
            BindableFakeChatModel(responses=[]), max_model_calls=0
        )


def test_spike_notes_cover_five_cases() -> None:
    notes = spike_notes()
    assert len(notes) == 5
    joined = " ".join(notes).lower()
    for case in ("default", "custom", "synchronous", "asynchronous", "nested"):
        assert case in joined


# ---------------------------------------------------------------------------
# Execution: output, usage, checkpoint, events
# ---------------------------------------------------------------------------


def test_execute_returns_summary_sources_usage_checkpoint() -> None:
    events: list[tuple] = []

    def on_event(event_type, run_id, task_id, payload):
        events.append((event_type, run_id, task_id, payload))

    model = BindableFakeChatModel(
        responses=[
            _final(
                "Recursion is self-reference. "
                "See https://example.org/recursion for detail."
            )
        ]
    )
    backend = DeepAgentsBackend(model, on_event=on_event)
    result = backend.execute(
        _attempt(), _definition(), _task(), _context()
    )
    assert isinstance(result, BackendResult)
    assert result.backend_id == "deepagents"
    assert result.checkpoint_ref == "deepagents-thread:attempt-1"
    assert "Recursion is self-reference" in result.output["summary"]
    assert "https://example.org/recursion" in result.output["sources"]
    assert result.usage["input_tokens"] > 0
    assert result.usage["output_tokens"] > 0
    assert result.usage["price_minor"] == 0
    record = backend.execution_record("attempt-1")
    assert record is not None
    assert record["status"] == "completed"
    assert record["thread_id"] == "attempt-1"
    assert record["checkpoint_ref"] == "deepagents-thread:attempt-1"
    assert record["receipt_id"] == "rcpt-da-attempt-1"
    assert record["model_calls"] == 1
    event_types = [e[0] for e in events]
    assert "swarm.backend.deepagents.started" in event_types
    assert "swarm.backend.deepagents.progress" in event_types
    assert "swarm.backend.deepagents.usage" in event_types
    assert "swarm.backend.deepagents.completed" in event_types
    assert all(e[1] == "run-1" and e[2] == "task-1" for e in events)


def test_execute_emits_usage_event_with_single_receipt_id() -> None:
    seen: list[dict] = []

    def on_event(event_type, run_id, task_id, payload):
        if event_type == "swarm.backend.deepagents.usage":
            seen.append(payload)

    backend = DeepAgentsBackend(
        BindableFakeChatModel(responses=[_final("done https://example.org/x")]),
        on_event=on_event,
    )
    backend.execute(_attempt(), _definition(), _task(), _context())
    assert len(seen) == 1
    assert seen[0]["receipt_id"] == "rcpt-da-attempt-1"
    assert seen[0]["usage"]["output_tokens"] > 0


# ---------------------------------------------------------------------------
# Governed delegation through swarm_spawn
# ---------------------------------------------------------------------------


def test_execute_delegates_through_governed_tool() -> None:
    calls: list[dict] = []

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        calls.append(
            {
                "parent_task_id": parent_task_id,
                "definition_id": definition_id,
                "task_input": task_input,
                "limits": limits,
                "idempotency_key": idempotency_key,
            }
        )
        return {
            "summary": "leaf findings",
            "sources": ["https://example.org/leaf"],
            "task_id": "task-leaf",
        }

    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-leaf-1"),
            _final("Combined: leaf findings. https://example.org/parent"),
        ]
    )
    backend = DeepAgentsBackend(model, delegate=delegate)
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert len(calls) == 1
    assert calls[0]["parent_task_id"] == "task-1"
    assert calls[0]["definition_id"] == "swarm/leaf@1.0.0"
    assert calls[0]["task_input"] == {"question": "q?"}
    # The model's 1000-token request is honoured (below the 5000 cap).
    assert calls[0]["limits"] == {"max_tokens": 1000}
    assert "leaf findings" in result.output["summary"]
    assert "https://example.org/leaf" in result.output["sources"]
    assert "https://example.org/parent" in result.output["sources"]
    record = backend.execution_record("attempt-1")
    assert record is not None
    assert record["tool_calls"] == 1


def test_delegate_request_capped_to_max_child_tokens() -> None:
    seen: list[dict] = []

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        seen.append(dict(limits))
        return {"summary": "ok", "sources": []}

    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "swarm_spawn",
                        "args": {
                            "definition": "swarm/leaf@1.0.0",
                            "task_input": {"question": "q?"},
                            "max_tokens": 999999,
                        },
                        "id": "call-cap-1",
                        "type": "tool_call",
                    }
                ],
            ),
            _final("done https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(
        model, delegate=delegate, max_child_tokens=5000
    )
    backend.execute(_attempt(), _definition(), _task(), _context())
    assert seen == [{"max_tokens": 5000}]


def test_execute_without_delegate_refuses_tool_call() -> None:
    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-nodelegate-1"),
            _final("No delegate was available. https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(model)
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    # The run completes; the refusal is reported to the model, not a crash.
    assert result.output["summary"].startswith("No delegate was available")
    assert "error" not in result.output


def test_delegate_admission_refusal_is_reported_to_model() -> None:
    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        raise BudgetError("run token budget would be exceeded")

    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-budget-1"),
            _final("Admission refused the child. https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(model, delegate=delegate)
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert "Admission refused" in result.output["summary"]
    assert result.output["sources"] == ["https://example.org/x"]


def test_delegate_permission_refusal_is_reported_to_model() -> None:
    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        raise AdmissionError("requested permissions not granted: ['search']")

    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-perm-1"),
            _final("Permission refused. https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(model, delegate=delegate)
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert "Permission refused" in result.output["summary"]


# ---------------------------------------------------------------------------
# The SDK's own delegation paths are closed (spike: default/custom)
# ---------------------------------------------------------------------------


def test_default_task_tool_is_absent() -> None:
    """The SDK default `task` tool is not available (spike: default)."""
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "subagent_type": "general-purpose",
                            "description": "do it",
                        },
                        "id": "call-task-1",
                        "type": "tool_call",
                    }
                ],
            ),
            _final("task tool was refused, finishing"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition())
    result = agent.invoke(
        {"messages": [{"role": "user", "content": "go"}]},
        config={"configurable": {"thread_id": "probe-task"}},
    )
    tool_messages = [m for m in result["messages"] if type(m).__name__ == "ToolMessage"]
    assert tool_messages
    assert "task is not available" in tool_messages[0].content


def test_execute_tool_is_absent() -> None:
    """No shell execution: `execute` is excluded (spike: custom)."""
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "execute",
                        "args": {"command": "echo hi"},
                        "id": "call-exec-1",
                        "type": "tool_call",
                    }
                ],
            ),
            _final("execute was refused, finishing"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition())
    result = agent.invoke(
        {"messages": [{"role": "user", "content": "go"}]},
        config={"configurable": {"thread_id": "probe-exec"}},
    )
    tool_messages = [m for m in result["messages"] if type(m).__name__ == "ToolMessage"]
    assert tool_messages
    assert "execute is not available" in tool_messages[0].content


def test_filesystem_write_is_denied() -> None:
    """Writes never reach the disk (spike: custom/tool admission)."""
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "file_path": "/notes.txt",
                            "content": "secret",
                        },
                        "id": "call-write-1",
                        "type": "tool_call",
                    }
                ],
            ),
            _final("write refused, done"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition())
    result = agent.invoke(
        {"messages": [{"role": "user", "content": "go"}]},
        config={"configurable": {"thread_id": "probe-write"}},
    )
    tool_messages = [m for m in result["messages"] if type(m).__name__ == "ToolMessage"]
    assert tool_messages
    assert "permission denied for write on /notes.txt" in tool_messages[0].content


def test_filesystem_delete_is_denied() -> None:
    """Delete is a write: denied by the same rule (spike: custom)."""
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "delete",
                        "args": {"file_path": "/notes.txt"},
                        "id": "call-delete-1",
                        "type": "tool_call",
                    }
                ],
            ),
            _final("delete refused, done"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition())
    result = agent.invoke(
        {"messages": [{"role": "user", "content": "go"}]},
        config={"configurable": {"thread_id": "probe-delete"}},
    )
    tool_messages = [m for m in result["messages"] if type(m).__name__ == "ToolMessage"]
    assert tool_messages
    assert "permission denied" in tool_messages[0].content


def test_filesystem_read_is_allowed_but_state_only() -> None:
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"file_path": "/notes.txt"},
                        "id": "call-read-1",
                        "type": "tool_call",
                    }
                ],
            ),
            _final("read done"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition())
    result = agent.invoke(
        {"messages": [{"role": "user", "content": "go"}]},
        config={"configurable": {"thread_id": "probe-read"}},
    )
    tool_messages = [m for m in result["messages"] if type(m).__name__ == "ToolMessage"]
    assert tool_messages
    # Ephemeral state backend: nothing was ever written, so the file is
    # simply absent — reads are allowed, writes are denied.
    assert "not found" in tool_messages[0].content
    assert "permission denied" not in tool_messages[0].content


# ---------------------------------------------------------------------------
# Usage dedup, reconciliation, compaction survival
# ---------------------------------------------------------------------------


def test_repeat_execute_does_not_rerun_or_recharge() -> None:
    delegate_calls: list[dict] = []

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        delegate_calls.append({"definition_id": definition_id})
        return {"summary": "leaf", "sources": ["https://example.org/leaf"]}

    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-dedup-1"),
            _final("done https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(model, delegate=delegate)
    attempt = _attempt()
    first = backend.execute(attempt, _definition(), _task(), _context())
    model_index_after_first = model.i
    second = backend.execute(attempt, _definition(), _task(), _context())
    assert second.output == first.output
    assert second.usage == first.usage
    assert second.checkpoint_ref == first.checkpoint_ref
    # The model was not invoked again and the child was not re-spawned.
    assert model.i == model_index_after_first
    assert len(delegate_calls) == 1
    record = backend.execution_record("attempt-1")
    assert record is not None
    assert record["receipt_id"] == "rcpt-da-attempt-1"


def test_reconcile_returns_recorded_outcome_without_rerun() -> None:
    model = BindableFakeChatModel(
        responses=[_final("done https://example.org/x")]
    )
    backend = DeepAgentsBackend(model)
    assert backend.reconcile("attempt-1") is None
    attempt = _attempt()
    first = backend.execute(attempt, _definition(), _task(), _context())
    model_index = model.i
    reconciled = backend.reconcile("attempt-1")
    assert reconciled is not None
    assert isinstance(reconciled, BackendResult)
    assert reconciled.output == first.output
    assert reconciled.usage == first.usage
    assert reconciled.checkpoint_ref == first.checkpoint_ref
    assert model.i == model_index
    assert backend.reconcile("no-such-attempt") is None


def test_tracking_survives_context_turnover() -> None:
    """Records live outside model history (Phase 4 gate).

    After an execution completes, the agent's model moves on through
    unrelated work; the first attempt's record and reconciled outcome
    are unchanged, with the same single receipt id.
    """
    model = BindableFakeChatModel(
        responses=[
            _final("first https://example.org/first"),
            _final("second https://example.org/second"),
        ]
    )
    backend = DeepAgentsBackend(model)
    first = backend.execute(
        _attempt("attempt-first"), _definition(), _task("task-first"), _context("task-first")
    )
    # Unrelated work on the same backend/model advances the history.
    backend.execute(
        _attempt("attempt-second"), _definition(), _task("task-second"), _context("task-second")
    )
    record = backend.execution_record("attempt-first")
    assert record is not None
    assert record["status"] == "completed"
    assert record["receipt_id"] == "rcpt-da-attempt-first"
    assert record["output_summary"] == first.output["summary"]
    reconciled = backend.reconcile("attempt-first")
    assert reconciled is not None
    assert reconciled.output == first.output
    assert reconciled.usage == first.usage


# ---------------------------------------------------------------------------
# Cancellation and resume from checkpoint
# ---------------------------------------------------------------------------


def test_cancellation_before_start_reports_cancelled_without_model_call() -> None:
    events: list[str] = []

    def on_event(event_type, run_id, task_id, payload):
        events.append(event_type)

    model = BindableFakeChatModel(responses=[_final("should not run")])
    backend = DeepAgentsBackend(
        model, on_event=on_event, is_cancelled=lambda task_id: True
    )
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert result.output.get("error") == "cancelled"
    assert model.i == 0
    assert "swarm.backend.deepagents.cancelled" in events
    record = backend.execution_record("attempt-1")
    assert record is not None
    assert record["status"] == "interrupted"


def test_cancellation_mid_run_then_resume_from_checkpoint() -> None:
    """Interrupt mid-run, then resume the same attempt (spike: sync).

    The delegate must run exactly once: resuming must not re-spawn
    the child, and the receipt id must not change.
    """
    delegate_calls: list[str] = []

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        delegate_calls.append(definition_id)
        return {"summary": "leaf", "sources": ["https://example.org/leaf"]}

    def is_cancelled(task_id: str) -> bool:
        # Cancel once the delegation has happened (i.e. after the
        # tools step), so the run stops before its final model call.
        return bool(delegate_calls)

    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-resume-1"),
            _final("resumed and done https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(
        model, delegate=delegate, is_cancelled=is_cancelled
    )
    attempt = _attempt()
    first = backend.execute(attempt, _definition(), _task(), _context())
    assert first.output.get("error") == "cancelled"
    assert len(delegate_calls) == 1
    record = backend.execution_record("attempt-1")
    assert record is not None
    assert record["status"] == "interrupted"
    assert record["receipt_id"] == "rcpt-da-attempt-1"

    # Cancellation clears; the same attempt resumes from its checkpoint.
    backend.is_cancelled = lambda task_id: False
    second = backend.execute(attempt, _definition(), _task(), _context())
    assert "error" not in second.output
    assert "resumed and done" in second.output["summary"]
    assert "https://example.org/leaf" in second.output["sources"]
    assert len(delegate_calls) == 1  # the child was NOT re-spawned
    record = backend.execution_record("attempt-1")
    assert record is not None
    assert record["status"] == "completed"
    assert record["receipt_id"] == "rcpt-da-attempt-1"


def test_model_call_budget_stops_run_as_interrupted() -> None:
    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-budget-model-1"),
            _final("should not be reached"),
            _final("still not reached"),
        ]
    )
    backend = DeepAgentsBackend(
        model,
        delegate=lambda **kwargs: {"summary": "leaf", "sources": []},
        max_model_calls=1,
    )
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert "model call budget exceeded" in (result.output.get("error") or "")
    record = backend.execution_record("attempt-1")
    assert record is not None
    assert record["status"] == "interrupted"


def test_tool_call_budget_refuses_second_delegation() -> None:
    delegate_calls: list[str] = []

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        delegate_calls.append(definition_id)
        return {"summary": "leaf", "sources": []}

    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-tb-1"),
            _tool_call("call-tb-2", question="second?"),
            _final("done https://example.org/x"),
        ]
    )
    backend = DeepAgentsBackend(model, delegate=delegate, max_tool_calls=1)
    backend.execute(_attempt(), _definition(), _task(), _context())
    assert len(delegate_calls) == 1


# ---------------------------------------------------------------------------
# Mixed dispatch: non-deepagents definitions go to the native backend
# ---------------------------------------------------------------------------


def test_non_deepagents_definition_forwards_to_native() -> None:
    native = NativeBackend(
        handlers={
            "swarm/leaf@1.0.0": lambda c, t: {
                "summary": "native leaf",
                "sources": ["https://example.org/native"],
            }
        }
    )
    backend = DeepAgentsBackend(
        BindableFakeChatModel(responses=[_final("unused")]),
        native_backend=native,
    )
    result = backend.execute(
        _attempt(), _definition("leaf", backend="native"), _task(), _context()
    )
    assert result.backend_id == "native"
    assert result.output["summary"] == "native leaf"
    assert backend.execution_record("attempt-1") is None


def test_register_handler_forwards_to_native_backend() -> None:
    backend = DeepAgentsBackend(
        BindableFakeChatModel(responses=[_final("unused")])
    )
    backend.register_handler(
        "swarm/leaf@1.0.0",
        lambda c, t: {"summary": "registered", "sources": []},
    )
    result = backend.execute(
        _attempt(), _definition("leaf", backend="native"), _task(), _context()
    )
    assert result.output["summary"] == "registered"


# ---------------------------------------------------------------------------
# Runtime integration: native -> Deep Agents -> native recursion
# ---------------------------------------------------------------------------


def _interop_runtime(*, total_tokens: int, max_depth: int = 3):
    """Runtime whose researcher is a Deep Agents agent.

    The delegate wires ``swarm_spawn`` to ``SwarmSession.spawn`` +
    ``wait``, so children spawned through the Deep Agents backend go
    through the same admission path as native children.
    """
    events: list[tuple] = []
    runtime_holder: dict = {}

    def delegate(*, parent_task_id, definition_id, task_input, limits, idempotency_key):
        runtime = runtime_holder["runtime"]
        parent = runtime.get_task(parent_task_id)
        assert parent is not None
        session = runtime.session_for(parent)
        definition = runtime.definitions[definition_id]
        handle = session.spawn(
            definition,
            TaskSpec(input=task_input, protocol="research-report/v1"),
            limits=ChildLimits(max_tokens=limits["max_tokens"]),
            idempotency_key=idempotency_key,
        )
        results = session.wait([handle], mode="all", timeout=30)
        assert results, "child produced no result"
        output = dict(results[0].output or {})
        output["task_id"] = handle.task_id
        return output

    model = BindableFakeChatModel(
        responses=[
            _tool_call("call-rt-1", question="Compare approaches to recursive delegation."),
            _final(
                "Deep research complete. "
                "See https://example.org/deepagents-interop for the comparison."
            ),
        ]
    )
    deep_backend = DeepAgentsBackend(
        model,
        delegate=delegate,
        on_event=lambda t, r, task_id, p: events.append((t, r, task_id, p)),
    )
    runtime = SwarmRuntime(
        backend=deep_backend,
        limits=RunLimits(
            total_tokens=total_tokens,
            max_descendants=12,
            max_active_executions=4,
            max_attempts_per_task=2,
            max_depth=max_depth,
            deadline_seconds=120,
        ),
    )
    runtime_holder["runtime"] = runtime

    coordinator = _definition("coordinator", backend="native")
    researcher = _definition("researcher", backend="deepagents")
    leaf = _definition("leaf", backend="native")

    def leaf_handler(context, task):
        return {
            "summary": f"Leaf research on: {context.task_input.get('question', '')}",
            "sources": ["https://example.org/leaf"],
        }

    def coordinator_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input.get("question", "")},
                protocol="research-report/v1",
            ),
            limits=ChildLimits(max_tokens=20000),
            idempotency_key="interop-research-1",
        )
        results = session.wait([handle], mode="all", timeout=60)
        child_summary = results[0].summary if results else "no result"
        return {
            "summary": f"Coordinated research: {child_summary}",
            "sources": ["https://example.org/interop"],
        }

    runtime.register_definition(coordinator, handler=coordinator_handler)
    runtime.register_definition(researcher)
    runtime.register_definition(leaf, handler=leaf_handler)
    return runtime, deep_backend, events


def test_native_to_deepagents_to_native_recursion_obeys_budgets() -> None:
    runtime, _deep_backend, events = _interop_runtime(total_tokens=100000)
    result = runtime.run(
        "interop", {"question": "Compare approaches to recursive delegation."}
    )
    assert result.status == TaskState.SUCCEEDED
    assert "Coordinated research" in result.summary
    assert "Deep research complete" in result.summary
    tree = runtime.task_tree(runtime.get_task(result.task_id).run_id)
    # Three levels: root(coordinator) -> researcher(deepagents) -> leaf(native).
    assert tree["task"] is not None
    assert len(tree["children"]) == 1
    researcher_node = tree["children"][0]
    assert len(researcher_node["children"]) == 1
    leaf_node = researcher_node["children"][0]
    assert leaf_node["task"].definition == "swarm/leaf@1.0.0"
    assert leaf_node["task"].state == TaskState.SUCCEEDED
    # The run ledger invariant holds after the whole recursion.
    run = runtime.get_run(researcher_node["task"].run_id)
    assert run is not None
    ledger = runtime._ledgers[run.id]
    ledger.check_invariant()
    assert ledger.total_tokens() <= 100000
    # The Deep Agents backend emitted typed events for the researcher task.
    deep_events = [
        e for e in events if e[0].startswith("swarm.backend.deepagents.")
    ]
    assert deep_events
    assert any(
        e[0] == "swarm.backend.deepagents.delegated" for e in deep_events
    )
    # The researcher attempt row carries the backend mapping.
    attempts = runtime.store.get_attempts(researcher_node["task"].id)
    assert attempts
    assert attempts[0].backend_id == "deepagents"
    assert attempts[0].checkpoint_ref is not None
    assert attempts[0].checkpoint_ref.startswith("deepagents-thread:")


def test_child_spawned_through_deepagents_cannot_exceed_admission() -> None:
    """A leaf that would exceed the run budget is refused, not spawned."""
    runtime, _deep_backend, _events = _interop_runtime(total_tokens=60)
    result = runtime.run(
        "interop", {"question": "Compare approaches to recursive delegation."}
    )
    # The coordinator (capped to the 60-token run budget) and the
    # researcher fit one at a time; the leaf's second 60-token
    # reservation does not fit, so admission refuses it and no leaf
    # task is created.
    assert result.status == TaskState.SUCCEEDED
    run_id = runtime.get_task(result.task_id).run_id
    tasks = runtime.store.list_tasks(run_id)
    definitions = {t.definition for t in tasks}
    assert "swarm/leaf@1.0.0" not in definitions
    assert "swarm/researcher@1.0.0" in definitions
    ledger = runtime._ledgers[run_id]
    ledger.check_invariant()


def test_nested_delegation_depth_is_enforced_through_deepagents() -> None:
    """A deep-agents child that spawns past max_depth is refused."""
    runtime, deep_backend, _events = _interop_runtime(
        total_tokens=100000, max_depth=2
    )
    leaf = runtime.definitions["swarm/leaf@1.0.0"]

    def deep_leaf_handler(context, task):
        # The leaf tries to nest one level deeper (depth 3 > max 2).
        try:
            session = runtime.session_for(task)
            handle = session.spawn(
                leaf,
                TaskSpec(
                    input={"question": "too deep"},
                    protocol="research-report/v1",
                ),
                limits=ChildLimits(max_tokens=1000),
            )
            session.wait([handle], mode="all", timeout=30)
            return {"summary": "nested anyway", "sources": ["https://example.org/x"]}
        except AdmissionError:
            return {
                "summary": "nesting refused at max depth",
                "sources": ["https://example.org/x"],
            }

    deep_backend.register_handler("swarm/leaf@1.0.0", deep_leaf_handler)
    result = runtime.run(
        "interop", {"question": "Compare approaches to recursive delegation."}
    )
    assert result.status == TaskState.SUCCEEDED
    run_id = runtime.get_task(result.task_id).run_id
    tasks = runtime.store.list_tasks(run_id)
    assert len(tasks) == 3  # root, researcher, leaf — no depth-3 task
    leaf_task = next(t for t in tasks if t.definition == "swarm/leaf@1.0.0")
    assert leaf_task.depth == 2
    leaf_result = runtime._results[leaf_task.id]
    assert "nesting refused at max depth" in leaf_result.summary


def test_async_subagent_path_has_no_local_admission() -> None:
    """Async delegation needs a remote server: refused, never attempted.

    The backend refuses async configuration at construction (see
    ``test_init_with_async_subagents_refused``); this test pins the
    reason: no async tool is exposed on a built agent, so a model
    cannot reach the async path at all.
    """
    model = BindableFakeChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "start_async_task",
                        "args": {
                            "subagent_type": "remote",
                            "description": "d",
                        },
                        "id": "call-async-1",
                        "type": "tool_call",
                    }
                ],
            ),
            _final("async was refused, finishing"),
        ]
    )
    backend = DeepAgentsBackend(model)
    agent = backend._agent_for(_definition())
    result = agent.invoke(
        {"messages": [{"role": "user", "content": "go"}]},
        config={"configurable": {"thread_id": "probe-async"}},
    )
    tool_messages = [m for m in result["messages"] if type(m).__name__ == "ToolMessage"]
    assert tool_messages
    # The async tools were never registered on the agent: there is no
    # local async path to reach, so the call fails as an unknown tool.
    assert "start_async_task is not a valid tool" in tool_messages[0].content
