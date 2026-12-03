"""Phase 6 evaluation — regression suite (plan §17).

The §23 first increment end to end (in-process and through the CLI),
plus the three runnable examples executed as subprocesses. These are
the regression gates: if any of them fails, the release is not shippable.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from test_evaluation_conformance import run_recursive_research

from pyagent_swarm.cli import main as cli_main
from pyagent_swarm.contracts import TaskState
from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = PACKAGE_ROOT / "examples"


def _run_example_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {"PYTHONPATH": str(PACKAGE_ROOT / "src"), "PATH": "/usr/bin:/bin"}
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=PACKAGE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_regression_first_increment_in_process():
    _, store, result, run_id = run_recursive_research(InMemoryRunStore())
    assert result.status == TaskState.SUCCEEDED
    assert result.sources == [
        "https://example.org/recursive-delegation",
        "https://example.org/bounded-budgets",
    ]
    tasks = store.list_tasks(run_id)
    assert len(tasks) == 3
    assert sorted(t.depth for t in tasks) == [0, 1, 2]


def test_regression_first_increment_via_cli(tmp_path: Path):
    """The §23 increment through `pyagent-swarm run` on a SQLite store."""
    store_path = tmp_path / "runs.db"
    spec = EXAMPLES / "recursive_research" / "research.swarm.json"
    rc = cli_main(
        [
            "run",
            str(spec),
            "--store",
            str(store_path),
        ]
    )
    assert rc == 0
    store = SqliteRunStore(store_path)
    try:
        runs = store.list_runs()
        assert len(runs) == 1
        tasks = store.list_tasks(runs[0].id)
        assert len(tasks) == 3
        assert all(t.state == TaskState.SUCCEEDED for t in tasks)
    finally:
        store.close()


def test_regression_recursive_research_example_direct():
    completed = _run_example_script(
        EXAMPLES / "recursive_research" / "run_example.py"
    )
    assert completed.returncode == 0, completed.stderr
    assert "grandchild exists: OK" in completed.stdout


def test_regression_recursive_research_example_blueprint():
    completed = _run_example_script(
        EXAMPLES / "recursive_research" / "run_example.py", "--blueprint"
    )
    assert completed.returncode == 0, completed.stderr
    assert "grandchild exists: OK" in completed.stdout


def test_regression_deepagents_interop_example():
    deepagents = pytest.importorskip("deepagents")
    assert deepagents.__version__ == "0.7.44"
    completed = _run_example_script(
        EXAMPLES / "deepagents_interop" / "run_example.py"
    )
    assert completed.returncode == 0, completed.stderr


def test_regression_deepagents_spike():
    deepagents = pytest.importorskip("deepagents")
    assert deepagents.__version__ == "0.7.44"
    completed = _run_example_script(EXAMPLES / "deepagents_interop" / "spike.py")
    assert completed.returncode == 0, completed.stderr


def test_regression_remote_delegation_example():
    completed = _run_example_script(
        EXAMPLES / "remote_delegation" / "run_example.py"
    )
    assert completed.returncode == 0, completed.stderr
