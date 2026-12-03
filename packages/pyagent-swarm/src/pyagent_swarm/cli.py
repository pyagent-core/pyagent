"""Command line interface for PyAgent Swarm (plan §16.4).

Subcommands (standalone ``pyagent-swarm`` executable)::

    pyagent-swarm validate research.swarm.json
    pyagent-swarm run research.swarm.json --workflow research --input-file request.json
    pyagent-swarm agents list [--spec research.swarm.json] [--registry PATH]
    pyagent-swarm leases list --registry PATH [--tenant TENANT] [--status ready|expired|all]
    pyagent-swarm mailboxes list --store PATH --run RUN_ID [--task TASK_ID]
    pyagent-swarm budgets show --store PATH --run RUN_ID
    pyagent-swarm runs list [--store PATH]
    pyagent-swarm effects list --store PATH --run RUN_ID [--task TASK_ID]
    pyagent-swarm report --store PATH --run RUN_ID --out report.html [--registry PATH]
    pyagent-swarm tasks tree RUN_ID [--store PATH]
    pyagent-swarm tasks cancel TASK_ID --reason "Request withdrawn" [--store PATH]

``--store`` accepts a SQLite file path or a Postgres DSN for the
inspection commands (``mailboxes``, ``budgets``, ``runs``,
``effects``, ``report``, ``tasks``); a path that is neither an
existing file nor a Postgres DSN is a missing-store error.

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
from datetime import UTC, datetime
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
        help="Store: SQLite file path or Postgres DSN "
        "(default: in-memory store).",
    )
    p_run.add_argument(
        "--idempotency-key",
        default=None,
        help="Idempotency key for the run (default: a fresh run).",
    )

    p_agents = sub.add_parser("agents", help="Inspect agent definitions.")
    agents_sub = p_agents.add_subparsers(dest="agents_command")
    p_list = agents_sub.add_parser(
        "list", help="List agent definitions from a spec file or registry."
    )
    p_list.add_argument("--spec", default=None, help="Path to a swarm spec file.")
    p_list.add_argument(
        "--registry",
        default=None,
        help="Path to a registry snapshot file (from Registry.dump_snapshot); "
        "takes precedence over --spec.",
    )

    p_leases = sub.add_parser("leases", help="Inspect registration leases.")
    leases_sub = p_leases.add_subparsers(dest="leases_command")
    p_leases_list = leases_sub.add_parser(
        "list", help="List registration leases from a registry snapshot."
    )
    p_leases_list.add_argument(
        "--registry", required=True, help="Path to a registry snapshot file."
    )
    p_leases_list.add_argument(
        "--tenant", default=None, help="Only show registrations for this tenant."
    )
    p_leases_list.add_argument(
        "--status",
        default="all",
        choices=("ready", "expired", "all"),
        help="Only show leases with this status (default: all).",
    )

    p_mailboxes = sub.add_parser("mailboxes", help="Inspect task mailboxes.")
    mailboxes_sub = p_mailboxes.add_subparsers(dest="mailboxes_command")
    p_mailboxes_list = mailboxes_sub.add_parser(
        "list", help="List stored messages per task mailbox for a run."
    )
    p_mailboxes_list.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path."
    )
    p_mailboxes_list.add_argument("--run", required=True, help="Run ID.")
    p_mailboxes_list.add_argument(
        "--task", default=None, help="Only show this task's mailbox."
    )

    p_budgets = sub.add_parser("budgets", help="Inspect run budgets.")
    budgets_sub = p_budgets.add_subparsers(dest="budgets_command")
    p_budgets_show = budgets_sub.add_parser(
        "show", help="Show a run's limits and settled usage from a store."
    )
    p_budgets_show.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path."
    )
    p_budgets_show.add_argument("--run", required=True, help="Run ID.")

    p_tasks = sub.add_parser("tasks", help="Inspect and cancel stored tasks.")
    tasks_sub = p_tasks.add_subparsers(dest="tasks_command")
    p_tree = tasks_sub.add_parser("tree", help="Print the task tree for a run.")
    p_tree.add_argument("run_id", help="Run ID.")
    p_tree.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path or Postgres DSN."
    )
    p_cancel = tasks_sub.add_parser("cancel", help="Mark a task cancelled.")
    p_cancel.add_argument("task_id", help="Task ID.")
    p_cancel.add_argument("--reason", required=True, help="Cancellation reason.")
    p_cancel.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path or Postgres DSN."
    )

    p_runs = sub.add_parser("runs", help="List stored runs.")
    runs_sub = p_runs.add_subparsers(dest="runs_command")
    p_runs_list = runs_sub.add_parser(
        "list", help="List runs recorded in a store."
    )
    p_runs_list.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path or Postgres DSN."
    )

    p_effects = sub.add_parser("effects", help="Inspect recorded effect intents.")
    effects_sub = p_effects.add_subparsers(dest="effects_command")
    p_effects_list = effects_sub.add_parser(
        "list", help="List effect intents for a run (or one task)."
    )
    p_effects_list.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path or Postgres DSN."
    )
    p_effects_list.add_argument("--run", required=True, help="Run ID.")
    p_effects_list.add_argument(
        "--task", default=None, help="Only show this task's effects."
    )

    p_report = sub.add_parser(
        "report", help="Render a run as a self-contained HTML report."
    )
    p_report.add_argument(
        "--store", default=_DEFAULT_STORE_PATH, help="SQLite store path or Postgres DSN."
    )
    p_report.add_argument("--run", required=True, help="Run ID.")
    p_report.add_argument("--out", required=True, help="Output HTML file path.")
    p_report.add_argument(
        "--registry",
        default=None,
        help="Optional registry snapshot file to join lease state.",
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
    from pyagent_swarm.runtime import SwarmRuntime, _is_postgres_dsn
    from pyagent_swarm.storage import InMemoryRunStore, SqliteRunStore

    plan = compile_spec(load_spec_file(args.spec))
    input_data: dict[str, Any] = {}
    if args.input_file:
        with Path(args.input_file).open("r", encoding="utf-8") as handle:
            input_data = json.load(handle)
        if not isinstance(input_data, dict):
            raise SwarmError(
                f"input file must contain a JSON object: {args.input_file}"
            )
    if args.store:
        plan.storage_path = args.store
        if _is_postgres_dsn(args.store):
            from pyagent_swarm.postgres_store import PostgresRunStore

            store: Any = PostgresRunStore(args.store)
        else:
            store = SqliteRunStore(args.store)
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
    if args.registry:
        return _cmd_agents_list_registry(args.registry)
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


def _load_registry_snapshot(path: str) -> list[dict[str, Any]] | None:
    """Read a registry snapshot file, or report why it cannot be read."""
    if not os.path.exists(path):
        print(
            f"no registry snapshot was found at {path} — nothing has been "
            "recorded there yet.",
            file=sys.stderr,
        )
        return None
    from pyagent_swarm.registry import load_registry_snapshot

    try:
        return load_registry_snapshot(path)
    except (OSError, ValueError, SwarmError) as exc:
        print(f"error: cannot read registry snapshot {path}: {exc}", file=sys.stderr)
        return None


def _cmd_agents_list_registry(path: str) -> int:
    registrations = _load_registry_snapshot(path)
    if registrations is None:
        return 1
    if not registrations:
        print("no agents registered.")
        return 0
    for entry in sorted(registrations, key=lambda e: str(e.get("id", ""))):
        verified = ", ".join(entry.get("verified_capabilities", [])) or "-"
        print(
            f"{entry.get('namespace')}/{entry.get('name')}@"
            f"{entry.get('version')}  "
            f"registration={entry.get('id')}  "
            f"tenant={entry.get('tenant')}  "
            f"readiness={entry.get('readiness')}  "
            f"verified={verified}"
        )
    return 0


def _lease_status(entry: dict[str, Any], now: datetime) -> str:
    """``"expired"`` when the lease has passed, else the readiness value."""
    expiry = entry.get("lease_expiry")
    if isinstance(expiry, str):
        try:
            if datetime.fromisoformat(expiry) <= now:
                return "expired"
        except ValueError:
            pass
    return str(entry.get("readiness", "?"))


def _cmd_leases_list(args: argparse.Namespace) -> int:
    registrations = _load_registry_snapshot(args.registry)
    if registrations is None:
        return 1
    now = datetime.now(UTC)
    shown: list[dict[str, Any]] = []
    for entry in registrations:
        if args.tenant is not None and entry.get("tenant") != args.tenant:
            continue
        status = _lease_status(entry, now)
        if args.status == "ready" and status != "ready":
            continue
        if args.status == "expired" and status != "expired":
            continue
        shown.append(entry)
    if not shown:
        print("no leases match.")
        return 0
    for entry in sorted(shown, key=lambda e: str(e.get("id", ""))):
        status = _lease_status(entry, now)
        print(
            f"{entry.get('id')}  "
            f"tenant={entry.get('tenant')}  "
            f"incarnation={entry.get('incarnation')}  "
            f"status={status}  "
            f"lease_expiry={entry.get('lease_expiry')}  "
            f"locator={entry.get('locator')}"
        )
    return 0


def _cmd_mailboxes_list(args: argparse.Namespace) -> int:
    store = _open_store(args.store)
    if store is None:
        return 1
    try:
        tasks = store.list_tasks(args.run)
        if args.task is not None:
            tasks = [task for task in tasks if task.id == args.task]
            if not tasks:
                print(
                    f"task {args.task} not found in run {args.run}.",
                    file=sys.stderr,
                )
                return 1
        if not tasks:
            print(f"no tasks recorded for run {args.run}.")
            return 0
        for task in tasks:
            messages = store.list_messages(task.id)
            print(
                f"{task.id} [{_task_state_label(task)}]  "
                f"{len(messages)} message(s)"
            )
            for envelope in messages:
                print(
                    f"  {envelope.message_id}  kind={envelope.kind}  "
                    f"sender={envelope.sender}  "
                    f"sequence={envelope.sequence}"
                )
    finally:
        _close_store(store)
    return 0


def _cmd_budgets_show(args: argparse.Namespace) -> int:
    store = _open_store(args.store)
    if store is None:
        return 1
    try:
        run = store.get_run(args.run)
        if run is None:
            print(
                f"run {args.run} not found in store {args.store}.",
                file=sys.stderr,
            )
            return 1
        tasks = store.list_tasks(args.run)
        settled_tokens = 0
        settled_cost_minor = 0
        for task in tasks:
            for receipt in store.get_receipts(task.id):
                settled_tokens += receipt.input_tokens + receipt.output_tokens
                settled_cost_minor += receipt.price_minor
        limits = run.limits
        print(f"run {run.id}  tenant={run.tenant}")
        print(f"  tasks: {len(tasks)}")
        print(
            f"  limits: total_tokens={limits.total_tokens}  "
            f"total_cost_minor={limits.total_cost_minor}  "
            f"max_descendants={limits.max_descendants}  "
            f"max_active_executions={limits.max_active_executions}  "
            f"max_depth={limits.max_depth}"
        )
        print(
            f"  settled: tokens={settled_tokens}  cost_minor={settled_cost_minor}"
        )
        print(
            f"  remaining: tokens={limits.total_tokens - settled_tokens}  "
            f"cost_minor={limits.total_cost_minor - settled_cost_minor}"
        )
        print(
            "  note: open reservations live in the runtime ledger, not "
            "the store, so remaining counts settled usage only."
        )
    finally:
        _close_store(store)
    return 0


def _open_store(path: str) -> Any | None:
    """Open the durable store at ``path`` (SQLite file or Postgres DSN).

    Returns ``None`` (after a clear message) when no store exists
    there: a tree/cancel against a path nothing ever recorded is a
    missing-store error, not an empty result.
    """
    from pyagent_swarm.runtime import _is_postgres_dsn

    if _is_postgres_dsn(path):
        from pyagent_swarm.postgres_store import PostgresRunStore

        return PostgresRunStore(path)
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


def _cmd_runs_list(args: argparse.Namespace) -> int:
    store = _open_store(args.store)
    if store is None:
        return 1
    try:
        runs = store.list_runs()
        if not runs:
            print(f"no runs recorded in store {args.store}.")
            return 0
        for run in runs:
            tasks = store.list_tasks(run.id)
            print(
                f"{run.id}  tenant={run.tenant}  principal={run.principal}  "
                f"tasks={len(tasks)}  total_tokens={run.limits.total_tokens}"
            )
    finally:
        _close_store(store)
    return 0


def _cmd_effects_list(args: argparse.Namespace) -> int:
    store = _open_store(args.store)
    if store is None:
        return 1
    try:
        run = store.get_run(args.run)
        if run is None:
            print(
                f"run {args.run} not found in store {args.store}.",
                file=sys.stderr,
            )
            return 1
        tasks = store.list_tasks(args.run)
        if args.task is not None:
            tasks = [task for task in tasks if task.id == args.task]
            if not tasks:
                print(
                    f"task {args.task} not found in run {args.run}.",
                    file=sys.stderr,
                )
                return 1
        shown = 0
        for task in tasks:
            for effect in store.get_effects(task.id):
                print(
                    f"{effect.operation_id}  task={task.id}  "
                    f"status={_status_label(effect.status)}  "
                    f"destination={effect.destination}"
                )
                shown += 1
        if shown == 0:
            print(f"no effect intents recorded for run {args.run}.")
    finally:
        _close_store(store)
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    store = _open_store(args.store)
    if store is None:
        return 1
    try:
        from pyagent_swarm.report import generate_run_report

        try:
            path = generate_run_report(
                store, args.run, args.out, registry_snapshot=args.registry
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    finally:
        _close_store(store)
    print(f"report written: {path}")
    return 0


def _close_store(store: Any) -> None:
    close = getattr(store, "close", None)
    if callable(close):
        close()


def _task_state_label(task: Any) -> str:
    state = getattr(task, "state", "?")
    return getattr(state, "value", str(state))


def _status_label(status: Any) -> str:
    """Label for a bare status value (an enum or its stored string)."""
    return getattr(status, "value", str(status))


def _format_task_tree(tasks: list[Any]) -> list[str]:
    """Indent tasks under their parents, roots first."""
    by_id = {}
    for task in tasks:
        task_id = getattr(task, "id", None)
        if task_id is not None:
            by_id[task_id] = task
    children: dict[str | None, list[Any]] = {}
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
    children: dict[str, list[Any]] = {}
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
        if args.command == "leases" and args.leases_command == "list":
            return _cmd_leases_list(args)
        if args.command == "mailboxes" and args.mailboxes_command == "list":
            return _cmd_mailboxes_list(args)
        if args.command == "budgets" and args.budgets_command == "show":
            return _cmd_budgets_show(args)
        if args.command == "tasks" and args.tasks_command == "tree":
            return _cmd_tasks_tree(args)
        if args.command == "tasks" and args.tasks_command == "cancel":
            return _cmd_tasks_cancel(args)
        if args.command == "runs" and args.runs_command == "list":
            return _cmd_runs_list(args)
        if args.command == "effects" and args.effects_command == "list":
            return _cmd_effects_list(args)
        if args.command == "report":
            return _cmd_report(args)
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
