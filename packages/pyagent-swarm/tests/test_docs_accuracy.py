"""Phase 6 — documentation accuracy is validated, not assumed.

Three checks:

1. Every fenced ```python block in every doc page actually executes
   (``tests/doc_snippet_runner.py`` runs each file's blocks in one
   subprocess, in order). Blocks tagged ``# requires-live: postgres``
   run only when a live server is reachable, else they are skipped
   with a recorded reason — never silently.
2. Every public API name in ``docs/api-reference.md`` resolves in
   the code.
3. Every CLI command in ``docs/cli-reference.md`` is exercised
   through ``pyagent_swarm.cli.main`` against real fixtures.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pyagent_swarm.cli import main as cli_main

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = PACKAGE_ROOT / "docs"
RUNNER = Path(__file__).resolve().parent / "doc_snippet_runner.py"

CONSOLE_RE = re.compile(r"^```console[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
API_NAME_RE = re.compile(r"`(pyagent_swarm[A-Za-z0-9_.]*)`")


def _live_postgres_dsn() -> str | None:
    """The test DSN when a live server answers, else None."""
    try:
        import psycopg
    except ImportError:
        return None
    try:
        from test_postgres_store import DSN
    except ImportError:
        return None
    try:
        conn = psycopg.connect(DSN, connect_timeout=3)
    except Exception:
        return None
    conn.close()
    return DSN


def _doc_files() -> list[Path]:
    return sorted(DOCS_DIR.rglob("*.md"))


# ---------------------------------------------------------------------------
# 1. Doc Python blocks execute
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", _doc_files(), ids=lambda p: str(p.relative_to(DOCS_DIR)))
def test_doc_python_blocks_execute(path: Path):
    text = path.read_text(encoding="utf-8")
    if "```python" not in text:
        pytest.skip("no Python blocks")
    dsn = _live_postgres_dsn()
    env = {
        "PYTHONPATH": str(PACKAGE_ROOT / "src"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    if dsn:
        env["PYAGENT_SWARM_PG_DSN"] = dsn
    cmd = [sys.executable, str(RUNNER), str(path)]
    if dsn:
        cmd += ["--live-postgres-dsn", dsn]
    completed = subprocess.run(
        cmd, cwd=PACKAGE_ROOT, env=env, capture_output=True, text=True, timeout=180
    )
    assert completed.returncode == 0, (
        f"{path.relative_to(DOCS_DIR)}:\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )


# ---------------------------------------------------------------------------
# 2. API reference names resolve
# ---------------------------------------------------------------------------


def _resolve_dotted(name: str) -> object:
    """Import ``name`` (module or dotted attribute) or raise."""
    parts = name.split(".")
    for depth in range(len(parts), 0, -1):
        module_name = ".".join(parts[:depth])
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        obj: object = module
        for attr in parts[depth:]:
            obj = getattr(obj, attr)
        return obj
    raise ImportError(f"cannot resolve {name}")


def test_api_reference_names_exist():
    text = (DOCS_DIR / "api-reference.md").read_text(encoding="utf-8")
    names = sorted(set(API_NAME_RE.findall(text)))
    assert names, "api-reference.md lists no pyagent_swarm names"
    missing = []
    for name in names:
        try:
            _resolve_dotted(name)
        except (ImportError, AttributeError):
            missing.append(name)
    assert missing == [], f"api-reference.md names that do not resolve: {missing}"


# ---------------------------------------------------------------------------
# 3. CLI reference commands are exercised
# ---------------------------------------------------------------------------


def _console_commands(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    commands: list[str] = []
    for block in CONSOLE_RE.findall(text):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("$ pyagent-swarm"):
                commands.append(line[2:].strip())
    return commands


def _build_cli_fixtures(tmp_path: Path) -> dict[str, str]:
    """A spec, a store with a completed run, a registry snapshot."""
    from test_evaluation_conformance import run_recursive_research

    from pyagent_swarm.contracts import TaskState
    from pyagent_swarm.registry import Registry
    from pyagent_swarm.storage import SqliteRunStore

    spec = tmp_path / "research.swarm.json"
    shutil.copy(
        PACKAGE_ROOT / "examples" / "recursive_research" / "research.swarm.json",
        spec,
    )
    store_path = tmp_path / "runs.db"
    store = SqliteRunStore(store_path)
    try:
        _, _, result, run_id = run_recursive_research(store)
        assert result.status == TaskState.SUCCEEDED
        tasks = store.list_tasks(run_id)
        task_ids = [t.id for t in tasks]
        root_id = next(t.id for t in tasks if t.parent_id is None)
        # A live, non-terminal task for the `tasks cancel` command:
        # `cancel` leaves terminal tasks alone, so the fixture needs
        # one task that is still running.
        from pyagent_swarm.contracts import Task, new_id

        live = Task(
            id=new_id("task"),
            run_id=run_id,
            parent_id=root_id,
            tenant="default",
            state=TaskState.RUNNING,
        )
        store.save_task(live)
        task_ids.append(live.id)
        child_id = live.id
    finally:
        store.close()
    registry = Registry(approved_definitions=frozenset({"digest-researcher"}))
    snapshot = tmp_path / "registry.json"
    registry.dump_snapshot(snapshot)
    return {
        "<spec>": str(spec),
        "<store>": str(store_path),
        "<run-id>": run_id,
        "<task-id>": child_id,
        "<registry>": str(snapshot),
        "<out>": str(tmp_path / "run.html"),
        "_task_ids": json.dumps(task_ids),
    }


def test_cli_reference_commands_execute(tmp_path: Path, capsys):
    commands = _console_commands(DOCS_DIR / "cli-reference.md")
    assert commands, "cli-reference.md lists no commands"
    fixtures = _build_cli_fixtures(tmp_path)
    task_ids = json.loads(fixtures.pop("_task_ids"))
    for command in commands:
        argv = shlex.split(command)
        assert argv[0] == "pyagent-swarm"
        argv = argv[1:]
        substituted = [
            fixtures.get(token, token) for token in argv
        ]
        rc = cli_main(substituted)
        if not substituted:
            assert rc == 2, f"`pyagent-swarm` should exit 2, got {rc}"
            continue
        assert rc == 0, f"`pyagent-swarm {' '.join(substituted)}` exited {rc}"
    # The cancel at the end really cancelled the child and its descendants.
    from pyagent_swarm.contracts import TaskState
    from pyagent_swarm.storage import SqliteRunStore

    store = SqliteRunStore(fixtures["<store>"])
    try:
        child = store.get_task(fixtures["<task-id>"])
        assert child is not None
        assert child.state == TaskState.CANCELLED
        remaining = [
            t for t in store.list_tasks(fixtures["<run-id>"])
            if t.id in task_ids and t.state != TaskState.CANCELLED
        ]
        assert len(remaining) == 3  # root, researcher, grandchild still succeeded
    finally:
        store.close()
