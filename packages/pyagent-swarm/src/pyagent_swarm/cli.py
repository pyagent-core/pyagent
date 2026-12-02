"""Command line interface for PyAgent Swarm (plan §16.4).

Subcommands (standalone ``pyagent-swarm`` executable)::

    pyagent-swarm validate research.swarm.json
    pyagent-swarm run research.swarm.json --workflow research --input-file request.json
    pyagent-swarm agents list [--spec research.swarm.json]
    pyagent-swarm tasks tree RUN_ID [--store PATH]
    pyagent-swarm tasks cancel TASK_ID --reason "Request withdrawn" [--store PATH]

Output is human-readable plain text, no colours. The runtime is
imported lazily inside the ``run`` command so importing this module
never pulls in the runtime (or its thread pool) for the read-only
commands.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from pyagent_swarm.contracts import SwarmError, TaskState
from pyagent_swarm.protocols import TaskLifecycle
from pyagent_swarm.spec import compile_spec, load_spec_file

__all__ = ["main"]

_DEFAULT_STORE_PATH = ".pyagent-swarm/runs.db"
_TERMINAL_STATES = frozenset(
    {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED, TaskState.TIMED_OUT}
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pyagent-swarm",
        description="PyAgent Swarm — governed recursive agent runtime (§16.4).",
    )
    sub = parser.add_subparsers(dest="command")

    p_validate = sub.add_parser(
        "validate", help="Validate a swarm spec file and print its digest."
    )
    p_validate.add_argument("spec", help="Path to a .json or .yaml swarm spec file.")

    p_run = sub.add_parser("run", help="Run a workflow from a swarm spec file.")
    p_run.add_argument("spec", help="Path to a .json or .yaml swarm spec file.")
    p_run.add_argument(
        "--workflow", default=None, help="Workflow name (default: spec workflow)."
    )
    p_run.add_argument(
        "--input-file", default=None, help="JSON file with the workflow input."
    )
    p_run.add_argument(
        "--store",
        default=None,
        help="SQLite store path (default: in-memory store).",
    )
    p_run.add_argument(
        "--idempotency-key",
        default=None,
        help="Idempotency key for the run (default: a fresh run).",
    )

    p_agents = sub.add_parser("agents", help="Inspect agent definitions.")
    agents_sub = p_agents.add_subparsers(dest="agents_command")
    p_list = agents_sub.add_parser(
        "list", help="List agent definitions from a spec file."
    )
    p_list.add_argument("--spec", default=None, help="Path to a swarm spec file.")

    p_tasks = sub.add_parser("tasks", help="Inspect and cancel stored tasks.")
    tasks_sub = p_tasks.add_subparsers(dest="tasks_command")
    p_tree = tasks_sub.add_parser("tree", help="Print the task tree for a run.")
    p_tree.add_argument("run_id", help="Run ID.")
    p_tree.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path."
    )
    p_cancel = tasks_sub.add_parser("cancel", help="Mark a task cancelled.")
    p_cancel.add_argument("task_id", help="Task ID.")
    p_cancel.add_argument("--reason", required=True, help="Cancellation reason.")
    p_cancel.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path."
    )
    return parser


def _cmd_validate(args: argparse.Namespace) -> int:
    plan = compile_spec(load_spec_file(args.spec))
    protocol_id = getattr(plan.protocol, "id", "?")
    print(f"OK: {args.spec}")
    print(f"  workflow: {plan.workflow} (version {plan.version})")
    print(
        "  agents: "
        + ", ".join(f"{d.name}@{d.version} [{d.backend}]" for d in plan.agents)
    )
    print(f"  protocol: {protocol_id}")
    print(f"  digest: {plan.spec_digest}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    """Run a workflow and print its result summary and task tree."""
    from pyagent_swarm.runtime import SwarmRuntime
    from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore

    plan = compile_spec(load_spec_file(args.spec))
    input_data: dict = {}
    if args.input_file:
        with Path(args.input_file).open("r", encoding="utf-8") as handle:
            input_data = json.load(handle)
        if not isinstance(input_data, dict):
            raise SwarmError(
                f"input file must contain a JSON object: {args.input_file}"
            )
    if args.store:
        plan.storage_path = args.store
        store: Any = SqliteRunStore(args.store)
    else:
        plan.storage_path = ":memory:"
        store = InMemoryRunStore()
    workflow = args.workflow or plan.workflow
    runtime = SwarmRuntime.from_spec(plan, store=store)
    result = runtime.run(
        workflow=workflow, input=input_data, idempotency_key=args.idempotency_key
    )
    print(f"workflow: {workflow}")
    print(f"task: {result.task_id}")
    print(f"status: {result.status}")
    if result.summary:
        print(f"summary: {result.summary}")
    if result.sources:
        print(f"sources: {', '.join(result.sources)}")
    _print_task_tree(runtime, result)
    return 0 if result.status == TaskState.SUCCEEDED else 1


def _print_task_tree(runtime: Any, result: Any) -> None:
    """Print the run's task tree when the runtime can supply it."""
    try:
        root_task = runtime.get_task(result.task_id)
        run_id = getattr(root_task, "run_id", None) if root_task is not None else None
        if run_id is None:
            return
        text = runtime.task_tree_text(run_id)
    except Exception:
        return
    print("task tree:")
    print(text)


def _cmd_agents_list(args: argparse.Namespace) -> int:
    if not args.spec:
        print("no spec given — pass --spec SPEC to list agent definitions.")
        return 0
    plan = compile_spec(load_spec_file(args.spec))
    if not plan.agents:
        print("no agents defined in spec.")
        return 0
    for definition in plan.agents:
        protocols = ", ".join(definition.protocols) if definition.protocols else "-"
        print(
            f"{definition.namespace}/{definition.name}@{definition.version}  "
            f"backend={definition.backend}  protocols={protocols}"
        )
    return 0


def _open_store(path: str) -> Any | None:
    """Open the durable SQLite store at ``path``.

    Returns ``None`` (after a clear message) when no store file exists
    there: a tree/cancel against a path nothing ever recorded is a
    missing-store error, not an empty result.
    """
    if not os.path.exists(path):
        print(
            f"no durable store was found at {path} — nothing has been "
            "recorded there yet.",
            file=sys.stderr,
        )
        print(
            "Run a workflow with --store PATH first, or pass --store PATH "
            "to a recorded store.",
            file=sys.stderr,
        )
        return None
    from pyagent_swarm.storage import SqliteRunStore

    return SqliteRunStore(path)


def _close_store(store: Any) -> None:
    close = getattr(store, "close", None)
    if callable(close):
        close()


def _task_state_label(task: Any) -> str:
    state = getattr(task, "state", "?")
    return getattr(state, "value", str(state))


def _format_task_tree(tasks: list) -> list[str]:
    """Indent tasks under their parents, roots first."""
    by_id = {}
    for task in tasks:
        task_id = getattr(task, "id", None)
        if task_id is not None:
            by_id[task_id] = task
    children: dict[str | None, list] = {}
    for task in tasks:
        parent_id = getattr(task, "parent_id", None)
        if parent_id is not None and parent_id not in by_id:
            parent_id = None
        children.setdefault(parent_id, []).append(task)
    lines: list[str] = []
    seen: set[str] = set()

    def walk(task: Any, depth: int) -> None:
        task_id = getattr(task, "id", "?")
        label = f"{'  ' * depth}{task_id} [{_task_state_label(task)}]"
        if task_id in seen:
            lines.append(label + " (already shown)")
            return
        seen.add(task_id)
        lines.append(label)
        if depth >= 100:
            return
        for child in children.get(task_id, []):
            walk(child, depth + 1)

    for root in children.get(None, []):
        walk(root, 0)
    for task in tasks:
        task_id = getattr(task, "id", None)
        if task_id is not None and task_id not in seen:
            walk(task, 0)
    return lines


def _cmd_tasks_tree(args: argparse.Namespace) -> int:
    store = _open_store(args.store)
    if store is None:
        return 1
    try:
        tasks = store.list_tasks(args.run_id)
    finally:
        _close_store(store)
    if not tasks:
        print(f"no tasks recorded for run {args.run_id}.")
        return 0
    print(f"run {args.run_id}:")
    for line in _format_task_tree(tasks):
        print(line)
    return 0


def _cancel_task_and_descendants(store: Any, task: Any, reason: str) -> int:
    """Mark ``task`` and its owned descendants CANCELLED in the store.

    Mirrors the runtime's cancel propagation, but against the durable
    store directly: terminal tasks are left alone, every other task is
    moved through the task lifecycle so the transition is legal.
    Returns the number of tasks cancelled.
    """
    tasks = store.list_tasks(task.run_id)
    children: dict[str, list] = {}
    for other in tasks:
        if other.parent_id is not None:
            children.setdefault(other.parent_id, []).append(other)
    count = 0
    stack = [task]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        if current.id in seen:
            continue
        seen.add(current.id)
        stack.extend(children.get(current.id, []))
        if current.state in _TERMINAL_STATES:
            continue
        try:
            updated = TaskLifecycle.transition(
                current, TaskState.CANCELLED, fencing_token="cli-cancel"
            )
        except SwarmError:
            continue
        store.save_task(updated)
        count += 1
    return count


def _cmd_tasks_cancel(args: argparse.Namespace) -> int:
    store = _open_store(args.store)
    if store is None:
        return 1
    try:
        task = store.get_task(args.task_id)
        if task is None:
            print(
                f"task {args.task_id} not found in store {args.store}.",
                file=sys.stderr,
            )
            return 1
        cancelled = _cancel_task_and_descendants(store, task, args.reason)
    finally:
        _close_store(store)
    if cancelled == 0:
        print(f"task {args.task_id} is already {task.state}; nothing to cancel.")
        return 0
    descendants = cancelled - 1
    print(
        f"cancelled task {args.task_id} and {descendants} descendant(s): "
        f"{args.reason}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``pyagent-swarm`` console script."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            return _cmd_validate(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "agents" and args.agents_command == "list":
            return _cmd_agents_list(args)
        if args.command == "tasks" and args.tasks_command == "tree":
            return _cmd_tasks_tree(args)
        if args.command == "tasks" and args.tasks_command == "cancel":
            return _cmd_tasks_cancel(args)
    except SwarmError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # CLI exits non-zero with a message, not a traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
