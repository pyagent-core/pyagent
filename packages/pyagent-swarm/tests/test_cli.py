"""Tests for pyagent_swarm.spec and pyagent_swarm.cli.

Covers spec compilation/validation/digests, spec file loading, and the
CLI validate / agents list / tasks tree / tasks cancel commands. The
``run`` command is not exercised here: it needs the runtime sibling,
and its end-to-end behaviour is the coordinator's integration test.
"""

import json
from pathlib import Path

import pytest

from pyagent_swarm.cli import main
from pyagent_swarm.contracts import SwarmError, Task, TaskState
from pyagent_swarm.spec import (
    compile_spec,
    default_recursive_research_spec,
    load_spec_file,
)
from pyagent_swarm.storage import SqliteRunStore


def _write_spec(tmp_path, spec=None):
    path = tmp_path / "research.swarm.json"
    path.write_text(
        json.dumps(spec if spec is not None else default_recursive_research_spec()),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# compile_spec
# ---------------------------------------------------------------------------


def test_compile_default_spec():
    plan = compile_spec(default_recursive_research_spec())
    assert plan.workflow == "recursive-research"
    assert plan.version == "1.0.0"
    assert len(plan.agents) == 2
    assert plan.agents[0].name == "coordinator"
    assert plan.agents[0].backend == "native"
    assert plan.agents[1].name == "researcher"
    assert plan.agents[1].backend == "deepagents"
    assert plan.protocol.id == "research-report/v1"
    assert plan.limits["max_depth"] == 3
    assert plan.limits["max_descendants"] == 12
    assert plan.limits["max_active_executions"] == 4
    assert plan.limits["max_attempts_per_task"] == 2
    assert plan.limits["total_tokens"] == 100000
    assert plan.limits["deadline_seconds"] == 600
    assert plan.storage_path == ".pyagent-swarm/runs.db"
    assert len(plan.spec_digest) == 64


def test_compile_spec_digest_deterministic():
    spec = default_recursive_research_spec()
    first = compile_spec(spec).spec_digest
    assert compile_spec(spec).spec_digest == first
    changed = dict(spec)
    changed["workflow"] = "other-workflow"
    assert compile_spec(changed).spec_digest != first


def test_compile_spec_rejects_bad_api_version():
    spec = default_recursive_research_spec()
    spec["api_version"] = "v1"
    with pytest.raises(SwarmError, match="api_version"):
        compile_spec(spec)


def test_compile_spec_rejects_empty_workflow_and_agents():
    spec = default_recursive_research_spec()
    spec["workflow"] = ""
    with pytest.raises(SwarmError, match="workflow"):
        compile_spec(spec)
    spec = default_recursive_research_spec()
    spec["agents"] = []
    with pytest.raises(SwarmError, match="agents"):
        compile_spec(spec)


def test_compile_spec_rejects_agent_missing_fields():
    spec = default_recursive_research_spec()
    spec["agents"] = [{"name": "orphan"}]
    with pytest.raises(SwarmError, match="missing"):
        compile_spec(spec)


def test_compile_spec_rejects_unknown_protocol():
    spec = default_recursive_research_spec()
    spec["protocol"] = "other-protocol/v9"
    with pytest.raises(SwarmError, match="protocol"):
        compile_spec(spec)


def test_compile_spec_rejects_out_of_range_limits():
    spec = default_recursive_research_spec()
    spec["limits"] = dict(spec["limits"], max_depth=0)
    with pytest.raises(SwarmError, match="max_depth"):
        compile_spec(spec)
    spec = default_recursive_research_spec()
    spec["limits"] = dict(spec["limits"], total_tokens=-5)
    with pytest.raises(SwarmError, match="total_tokens"):
        compile_spec(spec)


# ---------------------------------------------------------------------------
# load_spec_file
# ---------------------------------------------------------------------------


def test_load_spec_file_reads_json(tmp_path):
    path = _write_spec(tmp_path)
    loaded = load_spec_file(path)
    assert loaded["workflow"] == "recursive-research"
    assert loaded["agents"][0]["name"] == "coordinator"


def test_load_spec_file_rejects_unknown_suffix(tmp_path):
    path = tmp_path / "spec.txt"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(SwarmError, match="unsupported spec file type"):
        load_spec_file(path)


def test_load_spec_file_rejects_empty_file(tmp_path):
    path = tmp_path / "empty.json"
    path.write_text("", encoding="utf-8")
    with pytest.raises((SwarmError, ValueError)):
        load_spec_file(path)


# ---------------------------------------------------------------------------
# CLI: validate
# ---------------------------------------------------------------------------


def test_cli_validate_ok(tmp_path, capsys):
    path = _write_spec(tmp_path)
    assert main(["validate", str(path)]) == 0
    out = capsys.readouterr().out
    assert "OK" in out
    assert "recursive-research" in out
    assert "digest:" in out


def test_cli_validate_missing_file():
    assert main(["validate", "/nonexistent/research.swarm.json"]) != 0


def test_cli_validate_bad_spec(tmp_path):
    spec = default_recursive_research_spec()
    spec["api_version"] = "v1"
    path = _write_spec(tmp_path, spec)
    assert main(["validate", str(path)]) != 0


# ---------------------------------------------------------------------------
# CLI: agents list
# ---------------------------------------------------------------------------


def test_cli_agents_list_no_spec(capsys):
    assert main(["agents", "list"]) == 0
    assert "no spec given" in capsys.readouterr().out


def test_cli_agents_list_with_spec(tmp_path, capsys):
    path = _write_spec(tmp_path)
    assert main(["agents", "list", "--spec", str(path)]) == 0
    out = capsys.readouterr().out
    assert "coordinator" in out
    assert "researcher" in out
    assert "deepagents" in out


# ---------------------------------------------------------------------------
# CLI: tasks tree / cancel against a real SQLite store
# ---------------------------------------------------------------------------


def _seed_store(tmp_path):
    path = tmp_path / "runs.db"
    store = SqliteRunStore(path)
    store.save_task(Task(id="task-root", run_id="run-1", state=TaskState.RUNNING))
    store.save_task(
        Task(
            id="task-child",
            run_id="run-1",
            parent_id="task-root",
            state=TaskState.RUNNING,
        )
    )
    store.close()
    return path


def test_cli_tasks_tree_missing_store(tmp_path, capsys):
    missing = tmp_path / "missing.db"
    assert main(["tasks", "tree", "run-1", "--store", str(missing)]) != 0
    assert "no durable store" in capsys.readouterr().err


def test_cli_tasks_tree_lists_tasks(tmp_path, capsys):
    path = _seed_store(tmp_path)
    assert main(["tasks", "tree", "run-1", "--store", str(path)]) == 0
    out = capsys.readouterr().out
    assert "task-root" in out
    assert "task-child" in out


def test_cli_tasks_tree_empty_run(tmp_path, capsys):
    path = _seed_store(tmp_path)
    assert main(["tasks", "tree", "run-9", "--store", str(path)]) == 0
    assert "no tasks recorded for run run-9" in capsys.readouterr().out


def test_cli_tasks_cancel_marks_task_and_descendants_cancelled(tmp_path, capsys):
    path = _seed_store(tmp_path)
    assert (
        main(
            [
                "tasks",
                "cancel",
                "task-root",
                "--reason",
                "Request withdrawn",
                "--store",
                str(path),
            ]
        )
        == 0
    )
    assert "cancelled task task-root" in capsys.readouterr().out
    store = SqliteRunStore(path)
    try:
        assert store.get_task("task-root").state == TaskState.CANCELLED
        assert store.get_task("task-child").state == TaskState.CANCELLED
    finally:
        store.close()


def test_cli_tasks_cancel_unknown_task(tmp_path, capsys):
    path = _seed_store(tmp_path)
    assert (
        main(
            [
                "tasks",
                "cancel",
                "task-nope",
                "--reason",
                "Request withdrawn",
                "--store",
                str(path),
            ]
        )
        != 0
    )
    assert "not found" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# `run` command: §16.2 / §16.4 end-to-end with the shipped example spec
# ---------------------------------------------------------------------------


def test_cli_run_recursive_research_end_to_end(tmp_path, capsys):
    """`pyagent-swarm run` on the shipped spec succeeds with a 3-level tree."""
    spec = Path(__file__).parent.parent / "examples" / "recursive_research" / "research.swarm.json"
    if not spec.exists():
        pytest.skip(f"example spec missing: {spec}")
    input_file = tmp_path / "request.json"
    input_file.write_text(
        json.dumps({"question": "Compare approaches to recursive delegation."}),
        encoding="utf-8",
    )
    store = tmp_path / "runs.db"
    rc = main(
        [
            "run",
            str(spec),
            "--workflow",
            "recursive-research",
            "--input-file",
            str(input_file),
            "--store",
            str(store),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "status: succeeded" in out
    assert "[succeeded]" in out
    assert "Leaf research (depth 2)" in out
