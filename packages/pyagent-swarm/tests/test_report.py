"""Phase 6 tests — Studio views: the HTML run report and the new CLI
inspection commands (``runs list``, ``effects list``, ``report``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


import pytest
from test_evaluation_conformance import run_recursive_research

from pyagent_swarm.cli import main as cli_main
from pyagent_swarm.contracts import TaskState, new_id
from pyagent_swarm.effects import EffectTracker
from pyagent_swarm.report import (
    collect_run_report,
    generate_run_report,
    render_run_report,
)
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore


def _run_with_effect(store):
    """A real run plus one recorded effect intent, for the report.

    Returns ``(run_id, tasks, operation_id)``; the operation id is
    unique per run so the test is safe against a shared live Postgres
    database that already holds earlier runs' effects.
    """
    _, _, result, run_id = run_recursive_research(store)
    assert result.status == TaskState.SUCCEEDED
    tasks = store.list_tasks(run_id)
    operation_id = new_id("op_report")
    tracker = EffectTracker(store)
    tracker.register(
        operation_id, tasks[0].id, {"amount": 10}, "https://pay.example"
    )
    tracker.dispatch(operation_id, lambda intent: "receipt-123")
    return run_id, tasks, operation_id


def test_report_from_in_memory_run_contains_real_data():
    store = InMemoryRunStore()
    run_id, tasks, operation_id = _run_with_effect(store)
    data = collect_run_report(store, run_id)
    assert data["run_id"] == run_id
    assert data["task_count"] == 3
    assert data["settled_tokens"] == 0  # handler work settles zero usage
    assert data["total_effects"] == 1
    assert data["limits"]["total_tokens"] == 100_000
    assert data["remaining_tokens"] == 100_000
    # Every real task id and state is in the collected data.
    ids = {row["id"] for row in data["tasks"]}
    assert ids == {t.id for t in tasks}
    assert {row["state"] for row in data["tasks"]} == {"succeeded"}
    assert {row["depth"] for row in data["tasks"]} == {0, 1, 2}
    effect_rows = [row for row in data["tasks"] if row["effects"]]
    assert len(effect_rows) == 1
    effect = effect_rows[0]["effects"][0]
    assert effect["operation_id"] == operation_id
    assert effect["status"] == "acknowledged"
    # Boundaries list the controls; exercised ones carry run evidence.
    boundaries = {b["name"]: b for b in data["boundaries"]}
    assert boundaries["Admission"]["exercised"] is True
    assert boundaries["Effects"]["exercised"] is True


def test_report_html_contains_run_facts_not_canned_text(tmp_path: Path):
    store = InMemoryRunStore()
    run_id, tasks, operation_id = _run_with_effect(store)
    out = tmp_path / "report.html"
    path = generate_run_report(store, run_id, out)
    text = path.read_text(encoding="utf-8")
    assert run_id in text
    for task in tasks:
        assert task.id in text
    assert "succeeded" in text
    assert operation_id in text
    assert "acknowledged" in text
    assert "100000" in text  # the run's token limit
    assert "Admission" in text and "Budget" in text and "Effects" in text
    assert "<html" in text and "</html>" in text
    # The report is self-contained: no external references.
    assert "http://" not in text.replace("https://pay.example", "")
    assert "https://pay.example" in text  # the effect destination is data


def test_report_from_sqlite_store(tmp_path: Path):
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        run_id, tasks, _operation_id = _run_with_effect(store)
        data = collect_run_report(store, run_id)
        assert data["task_count"] == 3
        assert {row["id"] for row in data["tasks"]} == {t.id for t in tasks}
        html_text = render_run_report(data)
        assert run_id in html_text
        for task in tasks:
            assert task.id in html_text
    finally:
        store.close()


def test_report_from_postgres_store():
    """Postgres report, when the live server is reachable."""
    pytest.importorskip("psycopg")
    from test_postgres_store import DSN

    from pyagent_swarm.postgres_store import PostgresRunStore

    try:
        store = PostgresRunStore(DSN)
    except Exception as exc:
        pytest.skip(f"no live PostgreSQL server: {exc}")
    try:
        run_id, tasks, _operation_id = _run_with_effect(store)
        data = collect_run_report(store, run_id)
        assert data["task_count"] == 3
        assert {row["id"] for row in data["tasks"]} == {t.id for t in tasks}
    finally:
        store.close()


def test_report_unknown_run_raises():
    with pytest.raises(ValueError, match="not found"):
        collect_run_report(InMemoryRunStore(), "run_nope")


def test_report_with_registry_snapshot(tmp_path: Path):
    from pyagent_swarm.registry import Registry

    store = InMemoryRunStore()
    run_id, _, _ = _run_with_effect(store)
    registry = Registry(approved_definitions=frozenset({"digest-researcher"}))
    snapshot = tmp_path / "registry.json"
    registry.dump_snapshot(snapshot)
    out = tmp_path / "report.html"
    generate_run_report(store, run_id, out, registry_snapshot=snapshot)
    text = out.read_text(encoding="utf-8")
    assert "Registry snapshot" in text
    assert "0 registration(s)" in text


# ---------------------------------------------------------------------------
# CLI: runs list / effects list / report
# ---------------------------------------------------------------------------


def _sqlite_run(tmp_path: Path) -> tuple[Path, str, list[str], str]:
    store_path = tmp_path / "runs.db"
    store = SqliteRunStore(store_path)
    try:
        run_id, tasks, operation_id = _run_with_effect(store)
        return store_path, run_id, [t.id for t in tasks], operation_id
    finally:
        store.close()


def test_cli_runs_list(tmp_path: Path, capsys):
    store_path, run_id, _, _operation_id = _sqlite_run(tmp_path)
    assert cli_main(["runs", "list", "--store", str(store_path)]) == 0
    out = capsys.readouterr().out
    assert run_id in out
    assert "tasks=3" in out
    assert "total_tokens=100000" in out


def test_cli_runs_list_missing_store(tmp_path: Path, capsys):
    assert cli_main(["runs", "list", "--store", str(tmp_path / "nope.db")]) == 1
    assert "no durable store" in capsys.readouterr().err


def test_cli_effects_list(tmp_path: Path, capsys):
    store_path, run_id, _, operation_id = _sqlite_run(tmp_path)
    assert cli_main(["effects", "list", "--store", str(store_path), "--run", run_id]) == 0
    out = capsys.readouterr().out
    assert operation_id in out
    assert "acknowledged" in out
    assert "https://pay.example" in out


def test_cli_effects_list_single_task(tmp_path: Path, capsys):
    store_path, run_id, task_ids, operation_id = _sqlite_run(tmp_path)
    assert (
        cli_main(
            [
                "effects",
                "list",
                "--store",
                str(store_path),
                "--run",
                run_id,
                "--task",
                task_ids[0],
            ]
        )
        == 0
    )
    assert operation_id in capsys.readouterr().out


def test_cli_effects_list_unknown_run(tmp_path: Path, capsys):
    store_path, _, _, _ = _sqlite_run(tmp_path)
    assert (
        cli_main(
            ["effects", "list", "--store", str(store_path), "--run", "run_nope"]
        )
        == 1
    )
    assert "not found" in capsys.readouterr().err


def test_cli_effects_list_no_effects(tmp_path: Path, capsys):
    store_path = tmp_path / "runs.db"
    store = SqliteRunStore(store_path)
    try:
        _, _, _, run_id = run_recursive_research(store)
    finally:
        store.close()
    assert cli_main(["effects", "list", "--store", str(store_path), "--run", run_id]) == 0
    assert "no effect intents" in capsys.readouterr().out


def test_cli_report(tmp_path: Path, capsys):
    store_path, run_id, task_ids, _operation_id = _sqlite_run(tmp_path)
    out = tmp_path / "run.html"
    assert (
        cli_main(
            [
                "report",
                "--store",
                str(store_path),
                "--run",
                run_id,
                "--out",
                str(out),
            ]
        )
        == 0
    )
    assert "report written" in capsys.readouterr().out
    text = out.read_text(encoding="utf-8")
    assert run_id in text
    for task_id in task_ids:
        assert task_id in text


def test_cli_report_unknown_run(tmp_path: Path, capsys):
    store_path, _, _, _ = _sqlite_run(tmp_path)
    assert (
        cli_main(
            [
                "report",
                "--store",
                str(store_path),
                "--run",
                "run_nope",
                "--out",
                str(tmp_path / "x.html"),
            ]
        )
        == 1
    )
    assert "not found" in capsys.readouterr().err


def test_list_runs_across_stores(tmp_path: Path):
    """list_runs is implemented on all three store backends."""
    memory = InMemoryRunStore()
    _, _, _, run_id = run_recursive_research(memory)
    assert [r.id for r in memory.list_runs()] == [run_id]
    sqlite = SqliteRunStore(tmp_path / "runs.db")
    try:
        _, _, _, lite_run = run_recursive_research(sqlite)
        assert [r.id for r in sqlite.list_runs()] == [lite_run]
    finally:
        sqlite.close()
