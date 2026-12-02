"""Tests for pyagent_swarm.backends and pyagent_swarm.integrations.

Covers the native backend + model drivers, the Deep Agents stub, the
A2A stub (state mapping + refusal) and the MCP stub (never authorizes).
"""

from dataclasses import FrozenInstanceError

import pytest

from pyagent_swarm.backends import (
    AgentBackend,
    BackendResult,
    DeepAgentsBackend,
    ModelDriver,
    NativeBackend,
)
from pyagent_swarm.backends.deepagents import SUPPORTED_VERSION_RANGE, spike_notes
from pyagent_swarm.backends.native import (
    MockModelDriver,
    ModelTurn,
    TextCallableDriver,
    ToolCall,
)
from pyagent_swarm.context import ChildContext
from pyagent_swarm.contracts import (
    A2A_UNSUPPORTED,
    MCP_UNSUPPORTED,
    SPAWN_CONTROL_UNSUPPORTED,
    AgentDefinition,
    Capability,
    SwarmError,
    Task,
    TaskAttempt,
    TaskState,
    UnsupportedCapabilityError,
)
from pyagent_swarm.integrations.a2a import (
    AgentCard,
    RemoteAgentClient,
    map_local_state,
    map_remote_state,
)
from pyagent_swarm.integrations.mcp import MCPGateway


def _definition(
    name: str = "researcher",
    namespace: str = "swarm",
    version: str = "1.0.0",
    backend: str = "native",
) -> AgentDefinition:
    return AgentDefinition.create(
        namespace=namespace,
        name=name,
        version=version,
        backend=backend,
        instructions="Research the question.",
        tools=(),
        protocols=("research-report/v1",),
    )


def _attempt(attempt_id: str = "attempt-1") -> TaskAttempt:
    return TaskAttempt(id=attempt_id, task_id="task-1")


def _task() -> Task:
    return Task(id="task-1", run_id="run-1", definition="swarm/researcher@1.0.0")


def _context() -> ChildContext:
    return ChildContext(
        task_id="task-1",
        tenant="tenant-1",
        task_input={"question": "What is recursion?"},
    )


# ---------------------------------------------------------------------------
# Model drivers
# ---------------------------------------------------------------------------


def test_mock_driver_cycles_deterministically():
    driver = MockModelDriver(["first", "second"])
    state = {"messages": [{"role": "user", "content": "hello"}]}
    assert driver.step(state, [], {}).text == "first"
    assert driver.step(state, [], {}).text == "second"
    assert driver.step(state, [], {}).text == "first"
    assert driver.call_count == 3


def test_mock_driver_default_response_and_usage():
    driver = MockModelDriver()
    turn = driver.step({"messages": []}, [], {})
    assert turn.text
    assert turn.tool_calls == []
    assert turn.stop_reason == "stop"
    assert turn.usage["output_tokens"] == len(turn.text) // 4
    assert turn.usage["price_minor"] == 0
    assert driver.call_count == 1


def test_mock_driver_reports_no_tool_support():
    assert MockModelDriver.supports_tools is False
    assert MockModelDriver.model == "mock"


def test_text_driver_wraps_sync_callable():
    driver = TextCallableDriver(lambda messages: "hello")
    assert driver.supports_tools is False
    assert driver.model == "mock"
    turn = driver.step({"messages": [{"role": "user", "content": "hi"}]}, [], {})
    assert turn.text == "hello"
    assert turn.tool_calls == []
    assert turn.stop_reason == "stop"
    assert turn.usage == {
        "input_tokens": len("hi") // 4,
        "output_tokens": len("hello") // 4,
        "price_minor": 0,
    }


def test_text_driver_wraps_async_callable():
    async def _async_echo(messages):
        return "async hi"

    driver = TextCallableDriver(_async_echo, model="async-mock")
    assert driver.model == "async-mock"
    turn = driver.step({"messages": [{"role": "user", "content": "hello"}]}, [], {})
    assert turn.text == "async hi"
    assert turn.tool_calls == []


def test_tool_call_is_frozen():
    call = ToolCall(name="search", arguments={"q": "x"}, call_id="c1")
    assert call.name == "search"
    with pytest.raises(FrozenInstanceError):
        call.name = "other"  # type: ignore[misc]


def test_model_turn_defaults():
    turn = ModelTurn()
    assert turn.text == ""
    assert turn.tool_calls == []
    assert turn.stop_reason == "stop"
    assert turn.usage == {
        "input_tokens": 0,
        "output_tokens": 0,
        "price_minor": 0,
    }


# ---------------------------------------------------------------------------
# NativeBackend
# ---------------------------------------------------------------------------


def test_native_backend_advertises_capabilities():
    backend = NativeBackend()
    assert backend.name == "native"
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
    assert isinstance(backend, AgentBackend)


def test_native_backend_handler_returns_output():
    def handler(context, task):
        assert context.task_id == "task-1"
        return {"summary": "done", "sources": ["s1"]}

    backend = NativeBackend()
    backend.register_handler("swarm/researcher@1.0.0", handler)
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert isinstance(result, BackendResult)
    assert result.output == {"summary": "done", "sources": ["s1"]}
    assert result.checkpoint_ref == "ckpt-attempt-1"
    assert result.backend_id == "native"
    assert result.usage == {
        "input_tokens": 0,
        "output_tokens": 0,
        "price_minor": 0,
    }


def test_native_backend_short_id_registration_answers_full_lookup():
    backend = NativeBackend(
        handlers={"researcher@1.0.0": lambda c, t: {"summary": "short", "sources": []}}
    )
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert result.output["summary"] == "short"


def test_native_backend_namespaced_registration_answers_short_lookup():
    backend = NativeBackend()
    backend.register_handler(
        "swarm/researcher@1.0.0", lambda c, t: {"summary": "full", "sources": []}
    )
    # A short-form definition id resolves through the stored short key.
    assert "researcher@1.0.0" in backend._handlers


def test_native_backend_handler_error_is_reported_not_raised():
    def boom(context, task):
        raise ValueError("boom")

    backend = NativeBackend(handlers={"swarm/researcher@1.0.0": boom})
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert result.output == {"summary": "", "sources": [], "error": "boom"}
    assert result.usage == {
        "input_tokens": 0,
        "output_tokens": 0,
        "price_minor": 0,
    }


def test_native_backend_handler_must_return_dict():
    backend = NativeBackend(handlers={"swarm/researcher@1.0.0": lambda c, t: "nope"})
    with pytest.raises(SwarmError, match="did not return a dict"):
        backend.execute(_attempt(), _definition(), _task(), _context())


def test_native_backend_without_handler_or_driver_raises():
    backend = NativeBackend()
    with pytest.raises(SwarmError, match="no handler for"):
        backend.execute(_attempt(), _definition(), _task(), _context())


def test_native_backend_driver_fallback_single_step():
    backend = NativeBackend(driver=MockModelDriver(["driver says hi"]))
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert result.output == {"summary": "driver says hi", "sources": []}
    assert result.checkpoint_ref == "ckpt-attempt-1"
    assert result.backend_id == "native"


def test_native_backend_accepts_driver_positionally():
    # The runtime constructs the default backend as NativeBackend(driver).
    backend = NativeBackend(MockModelDriver(["positional"]))
    result = backend.execute(_attempt(), _definition(), _task(), _context())
    assert result.output["summary"] == "positional"


def test_model_driver_protocol():
    assert isinstance(MockModelDriver(), ModelDriver)
    assert isinstance(TextCallableDriver(lambda m: "x"), ModelDriver)


# ---------------------------------------------------------------------------
# Deep Agents stub
# ---------------------------------------------------------------------------


def test_deepagents_backend_init_raises():
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        DeepAgentsBackend()
    assert excinfo.value.diagnostic_code == SPAWN_CONTROL_UNSUPPORTED
    assert excinfo.value.capability == "spawn_admission"
    assert "Deep Agents" in str(excinfo.value)


def test_deepagents_check_reports_not_installed():
    assert SUPPORTED_VERSION_RANGE is None
    assert DeepAgentsBackend.check() == {
        "installed": False,
        "supported_range": None,
        "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
    }
    assert DeepAgentsBackend.name == "deepagents"
    assert DeepAgentsBackend.capabilities == frozenset()


def test_deepagents_execute_raises_without_instance():
    backend = DeepAgentsBackend.__new__(DeepAgentsBackend)
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        backend.execute(_attempt(), _definition(), _task(), _context())
    assert excinfo.value.diagnostic_code == SPAWN_CONTROL_UNSUPPORTED


def test_deepagents_spike_notes_cover_five_cases():
    notes = spike_notes()
    assert len(notes) == 5
    joined = " ".join(notes).lower()
    for case in ("default", "custom", "synchronous", "asynchronous", "nested"):
        assert case in joined


# ---------------------------------------------------------------------------
# A2A stub
# ---------------------------------------------------------------------------


def test_a2a_state_mapping_local_to_remote():
    assert RemoteAgentClient.map_local_state(TaskState.SUCCEEDED) == "completed"
    assert RemoteAgentClient.map_local_state(TaskState.FAILED) == "failed"
    assert RemoteAgentClient.map_local_state(TaskState.CANCELLED) == "canceled"
    assert RemoteAgentClient.map_local_state(TaskState.RUNNING) == "working"
    assert RemoteAgentClient.map_local_state(TaskState.PENDING) == "submitted"
    assert RemoteAgentClient.map_local_state(TaskState.IN_DOUBT) == "unknown"
    assert map_local_state(TaskState.SUCCEEDED) == "completed"


def test_a2a_state_mapping_remote_to_local():
    assert map_remote_state("completed") == TaskState.SUCCEEDED
    assert map_remote_state("failed") == TaskState.FAILED
    assert map_remote_state("canceled") == TaskState.CANCELLED
    assert map_remote_state("working") == TaskState.RUNNING
    assert map_remote_state("submitted") == TaskState.PENDING
    assert map_remote_state("unknown") == TaskState.IN_DOUBT


def test_a2a_unknown_remote_state_is_in_doubt():
    assert map_remote_state("bogus-state") == TaskState.IN_DOUBT
    assert map_remote_state("") == TaskState.IN_DOUBT


def test_a2a_delegate_raises_and_does_not_connect():
    card = AgentCard(
        name="remote",
        url="http://example.invalid",
        version="1.0.0",
        capabilities=["research"],
        skills=["search"],
    )
    client = RemoteAgentClient(card, tenant="tenant-1")
    assert client.card is card
    assert client.tenant == "tenant-1"
    assert client.enforcement_boundary == "external contract-only execution"
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        client.delegate({"question": "hi"})
    assert excinfo.value.diagnostic_code == A2A_UNSUPPORTED


# ---------------------------------------------------------------------------
# MCP stub
# ---------------------------------------------------------------------------


def test_mcp_authorize_never_authorizes():
    gateway = MCPGateway(tenant="tenant-1")
    assert gateway.tenant == "tenant-1"
    result = gateway.authorize_tool_call(
        "task-1", "read_file", {"path": "/etc/passwd"}
    )
    assert result["authorized"] is False
    assert result["diagnostic"] == MCP_UNSUPPORTED
    assert "MCP_UNSUPPORTED" in result["reason"]


def test_mcp_list_tools_empty_and_call_raises():
    gateway = MCPGateway(tenant="tenant-1")
    assert gateway.list_tools() == []
    with pytest.raises(UnsupportedCapabilityError) as excinfo:
        gateway.call_tool("task-1", "read_file", {"path": "/etc/passwd"})
    assert excinfo.value.diagnostic_code == MCP_UNSUPPORTED
