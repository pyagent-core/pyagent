"""Tests for pyagent_swarm.storage (component B, plan section 13)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyagent_swarm.contracts import (
    EffectIntent,
    MessageEnvelope,
    Run,
    Task,
    TaskAttempt,
    UsageReceipt,
)
from pyagent_swarm.storage import (
    Checkpoint,
    InMemoryRunStore,
    SqliteRunStore,
)

if TYPE_CHECKING:
    from pathlib import Path


def _run(run_id: str = "run_1") -> Run:
    return Run(id=run_id, tenant="tenant_1", principal="principal_1")


def _task(task_id: str = "task_1", run_id: str = "run_1") -> Task:
    return Task(
        id=task_id,
        run_id=run_id,
        tenant="tenant_1",
        definition="researcher@1.0.0",
        result={"summary": "done"},
    )


def _envelope(message_id: str, task_id: str = "task_1") -> MessageEnvelope:
    return MessageEnvelope(
        message_id=message_id,
        run_id="run_1",
        task_id=task_id,
        conversation_id="conv_1",
        sender="parent",
        recipient=task_id,
        kind="request",
        payload={"text": message_id},
    )


# ---------------------------------------------------------------------------
# Shared behaviour: exercised against both stores
# ---------------------------------------------------------------------------


def _exercise_round_trip(store) -> None:
    run = _run()
    task = _task()
    attempt = TaskAttempt(id="attempt_1", task_id="task_1", attempt_number=1)
    receipt = UsageReceipt(
        id="receipt_1",
        task_id="task_1",
        attempt_id="attempt_1",
        provider="acme",
        input_tokens=10,
        output_tokens=5,
        price_minor=42,
    )
    effect = EffectIntent(
        id="effect_1",
        operation_id="op_1",
        task_id="task_1",
        input_digest="digest_1",
    )
    envelope = _envelope("msg_1")
    checkpoint = {"state": "halfway", "step": 2}

    store.save_run(run)
    store.save_task(task)
    store.save_attempt(attempt)
    store.save_receipt(receipt)
    store.save_effect(effect)
    store.save_message(envelope)
    store.save_checkpoint("task_1", checkpoint)
    store.outbox_add(_envelope("msg_2"))

    assert store.get_run("run_1") == run
    assert store.get_task("task_1") == task
    assert store.get_task("missing") is None
    assert store.get_run("missing") is None
    assert store.list_tasks("run_1") == [task]
    assert store.list_tasks("other_run") == []
    assert store.get_attempts("task_1") == [attempt]
    assert store.get_attempts("missing") == []
    assert store.get_receipts("task_1") == [receipt]
    assert store.get_effects("task_1") == [effect]
    assert store.list_messages("task_1") == [envelope]
    assert store.list_messages("missing") == []
    assert store.get_checkpoint("task_1") == checkpoint
    assert store.get_checkpoint("missing") is None
    assert [e.message_id for e in store.outbox_pending()] == ["msg_2"]
    store.outbox_mark_dispatched("msg_2")
    assert store.outbox_pending() == []

    # Re-saving the same task updates it rather than duplicating it.
    updated = _task()
    updated.state_version = 3
    store.save_task(updated)
    assert store.get_task("task_1").state_version == 3
    assert len(store.list_tasks("run_1")) == 1


def test_in_memory_round_trip() -> None:
    _exercise_round_trip(InMemoryRunStore())


def test_sqlite_round_trip(tmp_path: Path) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        _exercise_round_trip(store)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# In-memory store: mutation isolation
# ---------------------------------------------------------------------------


def test_in_memory_mutation_isolation() -> None:
    store = InMemoryRunStore()
    task = _task()
    store.save_task(task)
    task.result = {"summary": "mutated after save"}
    assert store.get_task("task_1").result == {"summary": "done"}

    fetched = store.get_task("task_1")
    assert fetched is not None
    fetched.result = {"summary": "mutated after get"}
    assert store.get_task("task_1").result == {"summary": "done"}

    store.save_checkpoint("task_1", {"state": "a"})
    checkpoint = store.get_checkpoint("task_1")
    assert checkpoint is not None
    checkpoint["state"] = "mutated"
    assert store.get_checkpoint("task_1") == {"state": "a"}


def test_in_memory_recover_counts() -> None:
    store = InMemoryRunStore()
    store.save_run(_run())
    store.save_task(_task())
    store.save_task(_task("task_2"))
    store.save_attempt(TaskAttempt(id="a1", task_id="task_1"))
    assert store.recover() == {
        "runs": 1,
        "tasks": 2,
        "attempts": 1,
        "receipts": 0,
        "effects": 0,
        "messages": 0,
        "checkpoints": 0,
        "outbox": 0,
    }


# ---------------------------------------------------------------------------
# SQLite store: persistence across close/reopen, recover()
# ---------------------------------------------------------------------------


def test_sqlite_persists_across_close_reopen(tmp_path: Path) -> None:
    path = tmp_path / "runs.db"
    store = SqliteRunStore(path)
    run = _run()
    store.save_run(run)
    store.save_task(_task())
    store.save_task(_task("task_2"))
    store.save_attempt(TaskAttempt(id="a1", task_id="task_1"))
    store.save_receipt(UsageReceipt(id="r1", task_id="task_1"))
    store.save_effect(EffectIntent(id="e1", task_id="task_1"))
    store.save_message(_envelope("msg_1"))
    store.save_checkpoint("task_1", {"state": "halfway"})
    store.outbox_add(_envelope("msg_2"))
    before = store.recover()
    store.close()

    reopened = SqliteRunStore(path)
    try:
        assert reopened.recover() == before
        assert reopened.get_run("run_1") == run
        assert [t.id for t in reopened.list_tasks("run_1")] == [
            "task_1",
            "task_2",
        ]
        assert len(reopened.get_attempts("task_1")) == 1
        assert len(reopened.get_receipts("task_1")) == 1
        assert len(reopened.get_effects("task_1")) == 1
        assert [e.message_id for e in reopened.list_messages("task_1")] == [
            "msg_1"
        ]
        assert reopened.get_checkpoint("task_1") == {"state": "halfway"}
        assert [e.message_id for e in reopened.outbox_pending()] == ["msg_2"]
    finally:
        reopened.close()


def test_sqlite_recover_counts(tmp_path: Path) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        assert store.recover() == {
            "runs": 0,
            "tasks": 0,
            "attempts": 0,
            "receipts": 0,
            "effects": 0,
            "messages": 0,
            "checkpoints": 0,
            "outbox": 0,
        }
        store.save_run(_run())
        store.save_task(_task())
        store.outbox_add(_envelope("msg_1"))
        assert store.recover()["runs"] == 1
        assert store.recover()["tasks"] == 1
        assert store.recover()["outbox"] == 1
    finally:
        store.close()


def test_sqlite_list_tasks_ordered_by_created_at(tmp_path: Path) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        first = _task("task_1")
        second = _task("task_2")
        store.save_task(second)
        store.save_task(first)
        # Listing is by creation time, not save order: task_1 was
        # created before task_2 even though it was saved second.
        assert [t.id for t in store.list_tasks("run_1")] == [
            "task_1",
            "task_2",
        ]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Checkpoint dataclass
# ---------------------------------------------------------------------------


def test_checkpoint_dataclass_defaults() -> None:
    checkpoint = Checkpoint(task_id="task_1", definition_digest="d1")
    assert checkpoint.protocol_version == ""
    assert checkpoint.execution_state == {}
    assert checkpoint.pending_obligations == []
    assert checkpoint.artifact_refs == []
    assert checkpoint.created_at is not None
