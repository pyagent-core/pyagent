"""Coordinator integration tests — Phases 2-5 wiring.

Proves the pieces the phase workers left to the coordinator connect:
the Phase 2 registry on the runtime spawn path, mailbox registration
of runtime tasks, DeepAgentsBackend construction from a spec, Postgres
store selection from a DSN (runtime and CLI), and the CLI ``run``
command end to end. Stdlib only except where a test needs the optional
``deepagents`` or ``psycopg`` extras (those skip cleanly without them).
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest

from pyagent_swarm.cli import main
from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    Capability,
    ChildLimits,
    RunLimits,
    TaskSpec,
    TaskState,
)
from pyagent_swarm.policy import AllocationLedger, PolicyEngine
from pyagent_swarm.registry import (
    RegistrationRequest,
    Registry,
)
from pyagent_swarm.runtime import SwarmRuntime
from pyagent_swarm.spec import compile_spec, default_recursive_research_spec
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore

if TYPE_CHECKING:
    from pathlib import Path

try:
    from pyagent_swarm.postgres_store import PostgresRunStore
except Exception:  # pragma: no cover - psycopg not installed
    PostgresRunStore = None  # type: ignore[assignment]


def _report(summary: str) -> dict:
    return {"summary": summary, "sources": ["https://example.org/source-1"]}


def _researcher(backend: str = "native") -> AgentDefinition:
    return AgentDefinition.create(
        namespace="swarm",
        name="researcher",
        version="1.0.0",
        backend=backend,
        instructions="Research a question.",
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )


def _coordinator() -> AgentDefinition:
    return AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Coordinate research.",
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )


def _pg_dsn() -> str | None:
    """The Postgres DSN for live tests, or None to skip.

    Reads ``PYAGENT_SWARM_PG_DSN`` first; otherwise reuses the DSN
    from the Phase 3 Postgres tests instead of duplicating it here.
    """
    dsn = os.environ.get("PYAGENT_SWARM_PG_DSN")
    if dsn:
        return dsn
    try:
        from test_postgres_store import DSN

        return str(DSN)
    except Exception:
        return None


def _live_pg_store() -> PostgresRunStore:
    """Open a live Postgres store, or skip when no server is present."""
    if PostgresRunStore is None:
        pytest.skip("psycopg is not installed")
    dsn = _pg_dsn()
    if not dsn:
        pytest.skip("no Postgres DSN configured (PYAGENT_SWARM_PG_DSN)")
    try:
        return PostgresRunStore(dsn)
    except Exception as exc:
        pytest.skip(f"no live PostgreSQL server: {exc}")


# ---------------------------------------------------------------------------
# Phase 2 registry hook on the runtime spawn path
# ---------------------------------------------------------------------------


def test_registry_hook_blocks_unregistered_spawn_then_allows_registered():
    """A runtime wired with a Registry refuses unregistered spawns.

    The Phase 2 worker left the runtime hook to the coordinator:
    ``SwarmRuntime(registry=...)`` must pass the registry to the
    per-run PolicyEngine, so delegation to an unregistered definition
    raises AdmissionError, and registration admits it.
    """
    researcher = _researcher()
    coordinator = _coordinator()
    registry = Registry(
        approved_definitions=frozenset({researcher.digest}),
        allowed_namespaces=frozenset({"swarm"}),
        lease_seconds=300,
    )
    runtime = SwarmRuntime(
        store=InMemoryRunStore(), registry=registry, tenant="default"
    )

    def coordinator_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": "test"},
                protocol="research-report/v1",
            ),
            limits=ChildLimits(max_tokens=5000),
        )
        results = session.wait([handle], mode="all", timeout=30)
        return _report(f"Coordinated: {results[0].summary if results else 'none'}")

    runtime.register_definition(coordinator, handler=coordinator_handler)
    runtime.register_definition(researcher, handler=lambda c, t: _report("leaf"))

    run = runtime.create_run({"question": "test"})
    root = runtime._root_task(run.id)
    assert root is not None
    session = runtime.session_for(root)

    # Unregistered: the spawn path refuses before dispatch.
    with pytest.raises(AdmissionError, match="no live registration"):
        session.spawn(
            researcher,
            TaskSpec(input={"question": "test"}, protocol="research-report/v1"),
            limits=ChildLimits(max_tokens=5000),
        )

    # Register the researcher; the same spawn is now admitted.
    token = registry.issue_bootstrap("default")
    registry.register(
        token,
        RegistrationRequest(
            tenant="default",
            principal="host",
            namespace="swarm",
            name="researcher",
            version="1.0.0",
            definition_digest=researcher.digest,
            locator="local://researcher-1",
            protocols=frozenset({"research-report/v1"}),
            advertised_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
            verified_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
            readiness="ready",
        ),
    )
    handle = session.spawn(
        researcher,
        TaskSpec(input={"question": "test"}, protocol="research-report/v1"),
        limits=ChildLimits(max_tokens=5000),
    )
    results = session.wait([handle], mode="all", timeout=30)
    assert results[0].status == TaskState.SUCCEEDED
    assert results[0].summary == "leaf"


def test_runtime_registers_tasks_with_mailbox_router():
    """Every runtime task is registered with the mailbox router.

    The Phase 2 peer policy is checked against this tree: the root
    with no parent, each child under its parent.
    """
    researcher = _researcher()
    coordinator = _coordinator()
    runtime = SwarmRuntime(store=InMemoryRunStore())

    def coordinator_handler(context, task):
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(input={"question": "test"}, protocol="research-report/v1"),
            limits=ChildLimits(max_tokens=5000),
        )
        results = session.wait([handle], mode="all", timeout=30)
        return _report(f"Coordinated: {results[0].summary if results else 'none'}")

    runtime.register_definition(coordinator, handler=coordinator_handler)
    runtime.register_definition(researcher, handler=lambda c, t: _report("leaf"))
    result = runtime.run("test", {"question": "test"})
    assert result.status == TaskState.SUCCEEDED

    tree = runtime.task_tree(runtime.get_task(result.task_id).run_id)
    assert len(tree["children"]) == 1
    child_id = tree["children"][0]["task"].id
    root_id = tree["task"].id
    assert runtime.mailbox_router.parent_of(child_id) == root_id
    assert runtime.mailbox_router.parent_of(root_id) is None


def test_policy_engine_without_registry_preserves_phase1_behaviour():
    """Without a registry, PolicyEngine admits as in Phase 1."""
    ledger = AllocationLedger("run-1", RunLimits(total_tokens=1000))
    policy = PolicyEngine(ledger)
    assert policy.registry is None


# ---------------------------------------------------------------------------
# Phase 4: DeepAgentsBackend construction from a spec
# ---------------------------------------------------------------------------


def test_from_spec_deepagents_falls_back_without_model():
    """Without a model, deepagents definitions keep the mock handler."""
    from pyagent_swarm.backends.native import NativeBackend

    plan = compile_spec(default_recursive_research_spec())
    runtime = SwarmRuntime.from_spec(plan, store=InMemoryRunStore())
    assert isinstance(runtime.backend, NativeBackend)
    result = runtime.run("recursive-research", {"question": "What is 2+2?"})
    assert result.status == TaskState.SUCCEEDED


def test_from_spec_deepagents_backend_wired_with_fake_model():
    """With a model, from_spec builds the real DeepAgentsBackend.

    The researcher's fake model reports without delegating, so the
    run completes through the real backend's mixed dispatch: the
    native coordinator handler spawns the Deep Agents researcher,
    whose result the coordinator combines.
    """
    pytest.importorskip("deepagents")
    pytest.importorskip("langchain_core")
    from langchain_core.language_models.fake_chat_models import (
        FakeMessagesListChatModel,
    )
    from langchain_core.messages import AIMessage

    from pyagent_swarm.backends import DeepAgentsBackend

    class BindableFakeChatModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):  # type: ignore[no-untyped-def]
            return self

    model = BindableFakeChatModel(
        responses=[
            AIMessage(content="Fake research complete: delegation is governed.")
        ]
    )
    plan = compile_spec(default_recursive_research_spec())
    runtime = SwarmRuntime.from_spec(
        plan, store=InMemoryRunStore(), model=model
    )
    assert isinstance(runtime.backend, DeepAgentsBackend)
    result = runtime.run("recursive-research", {"question": "What is 2+2?"})
    assert result.status == TaskState.SUCCEEDED


# ---------------------------------------------------------------------------
# Phase 3: Postgres store selection from a DSN
# ---------------------------------------------------------------------------


def test_store_for_plan_selects_sqlite_and_memory(tmp_path: Path):
    plan = compile_spec(default_recursive_research_spec())
    plan.storage_path = str(tmp_path / "runs.db")
    assert isinstance(SwarmRuntime._store_for_plan(plan), SqliteRunStore)
    plan.storage_path = ":memory:"
    assert isinstance(SwarmRuntime._store_for_plan(plan), InMemoryRunStore)


def test_store_for_plan_selects_postgres_for_dsn():
    """A Postgres DSN selects PostgresRunStore (live server)."""
    store = _live_pg_store()
    try:
        plan = compile_spec(default_recursive_research_spec())
        plan.storage_path = _pg_dsn()
        selected = SwarmRuntime._store_for_plan(plan)
        assert isinstance(selected, PostgresRunStore)
        selected.close()
    finally:
        store.close()


def test_cli_run_with_postgres_store(tmp_path: Path):
    """CLI ``run --store <postgres DSN>`` executes against Postgres."""
    dsn = _pg_dsn()
    if PostgresRunStore is None:
        pytest.skip("psycopg is not installed")
    if not dsn:
        pytest.skip("no Postgres DSN configured (PYAGENT_SWARM_PG_DSN)")
    try:
        PostgresRunStore(dsn).close()
    except Exception as exc:
        pytest.skip(f"no live PostgreSQL server: {exc}")
    spec_path = tmp_path / "research.swarm.json"
    spec_path.write_text(
        json.dumps(default_recursive_research_spec()), encoding="utf-8"
    )
    assert main(["run", str(spec_path), "--store", dsn]) == 0


def test_cli_run_end_to_end_in_memory(tmp_path: Path):
    """CLI ``run`` executes the shipped workflow end to end."""
    spec_path = tmp_path / "research.swarm.json"
    spec_path.write_text(
        json.dumps(default_recursive_research_spec()), encoding="utf-8"
    )
    assert main(["run", str(spec_path)]) == 0


def test_cli_run_with_sqlite_store(tmp_path: Path):
    """CLI ``run --store <sqlite path>`` executes against SQLite."""
    spec_path = tmp_path / "research.swarm.json"
    spec_path.write_text(
        json.dumps(default_recursive_research_spec()), encoding="utf-8"
    )
    store_path = tmp_path / "runs.db"
    assert main(["run", str(spec_path), "--store", str(store_path)]) == 0
    assert store_path.exists()
