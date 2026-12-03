"""Studio run report — a verifiable HTML view of one run (plan §16, §18).

Renders a run from any :class:`~pyagent_swarm.storage.RunStore`
(in-memory, SQLite, Postgres) into a single self-contained HTML file:
run summary and budgets, the task tree with states, attempts, usage
receipts, effect intents, mailboxes, checkpoints, pending outbox, and
the enforcement boundaries that governed the run.

The report contains only data read from the store at generation time —
no canned text. :func:`collect_run_report` returns the structured data
so tests can assert on it without parsing HTML; :func:`render_run_report`
turns that data into HTML; :func:`generate_run_report` does both and
writes the file.
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pyagent_swarm.contracts import Run, Task

__all__ = [
    "collect_run_report",
    "generate_run_report",
    "render_run_report",
]

#: Enforcement boundaries every run is subject to, with the evidence
#: the report looks for in the run's own data. A boundary is listed as
#: "exercised" only when the run's data shows it; otherwise it is
#: listed as "in force" with no run evidence claimed.
_ENFORCEMENT_BOUNDARIES: tuple[tuple[str, str, str], ...] = (
    (
        "Admission",
        "Depth, descendant-count, deadline and permission checks on every spawn.",
        "tasks",
    ),
    (
        "Budget",
        "One hierarchical allocation ledger per run; settled + reserved "
        "never exceeds the root allocation.",
        "receipts",
    ),
    (
        "Protocol",
        "Outputs validated against the task's protocol profile before a "
        "task may complete.",
        "tasks",
    ),
    (
        "Lifecycle",
        "Tasks move through TaskLifecycle with fencing tokens and "
        "version checks; stale attempts cannot commit.",
        "attempts",
    ),
    (
        "Mailbox",
        "Parent/child delivery by default; peer delivery only on an "
        "explicit, expirable PeerGrant.",
        "messages",
    ),
    (
        "Effects",
        "External effects carry stable operation ids; an unknown outcome "
        "is IN_DOUBT and is never re-dispatched automatically.",
        "effects",
    ),
    (
        "Credentials",
        "Workers receive opaque credential handles; secrets are scrubbed "
        "from results and never appear in audit logs.",
        "effects",
    ),
)


def _state_label(state: Any) -> str:
    return getattr(state, "value", str(state))


def _tokens(receipts: list[Any]) -> tuple[int, int]:
    total = sum(
        int(getattr(r, "input_tokens", 0)) + int(getattr(r, "output_tokens", 0))
        for r in receipts
    )
    cost = sum(int(getattr(r, "price_minor", 0)) for r in receipts)
    return total, cost


def collect_run_report(store: Any, run_id: str) -> dict[str, Any]:
    """Read one run's full durable state from ``store``.

    Raises ``ValueError`` when no such run exists. The returned dict is
    JSON-able (plain dicts, lists, strings, ints, bools) and is the
    single source for :func:`render_run_report`.
    """
    run: Run | None = store.get_run(run_id)
    if run is None:
        raise ValueError(f"run {run_id} not found in store")
    tasks: list[Task] = store.list_tasks(run_id)
    task_rows: list[dict[str, Any]] = []
    total_tokens = 0
    total_cost = 0
    total_attempts = 0
    total_effects = 0
    total_messages = 0
    for task in tasks:
        attempts = store.get_attempts(task.id)
        receipts = store.get_receipts(task.id)
        effects = store.get_effects(task.id)
        messages = store.list_messages(task.id)
        checkpoint = store.get_checkpoint(task.id)
        tokens, cost = _tokens(receipts)
        total_tokens += tokens
        total_cost += cost
        total_attempts += len(attempts)
        total_effects += len(effects)
        total_messages += len(messages)
        task_rows.append(
            {
                "id": task.id,
                "parent_id": task.parent_id,
                "definition": task.definition,
                "state": _state_label(task.state),
                "depth": int(task.depth),
                "attempts": len(attempts),
                "attempt_states": [_state_label(a.state) for a in attempts],
                "tokens": tokens,
                "cost_minor": cost,
                "effects": [
                    {
                        "operation_id": e.operation_id,
                        "status": _state_label(e.status),
                        "destination": str(getattr(e, "destination", "")),
                    }
                    for e in effects
                ],
                "messages": [
                    {
                        "message_id": m.message_id,
                        "kind": m.kind,
                        "sender": m.sender,
                        "sequence": int(getattr(m, "sequence", 0)),
                    }
                    for m in messages
                ],
                "has_checkpoint": checkpoint is not None,
                "checkpoint_keys": sorted(checkpoint.keys()) if checkpoint else [],
            }
        )
    outbox = [
        {"message_id": m.message_id, "task_id": m.task_id, "kind": m.kind}
        for m in store.outbox_pending()
    ]
    limits = run.limits
    boundaries: list[dict[str, Any]] = []
    evidence_counts = {
        "tasks": len(tasks),
        "receipts": total_tokens,
        "attempts": total_attempts,
        "messages": total_messages,
        "effects": total_effects,
    }
    for name, description, evidence_key in _ENFORCEMENT_BOUNDARIES:
        count = evidence_counts[evidence_key]
        boundaries.append(
            {
                "name": name,
                "description": description,
                "exercised": count > 0,
                "evidence": f"{count} record(s) in this run"
                if count > 0
                else "in force; no records in this run",
            }
        )
    return {
        "run_id": run.id,
        "tenant": run.tenant,
        "principal": run.principal,
        "root_task_id": run.root_task_id,
        "limits": {
            "total_tokens": int(limits.total_tokens),
            "total_cost_minor": int(limits.total_cost_minor),
            "max_descendants": int(limits.max_descendants),
            "max_active_executions": int(limits.max_active_executions),
            "max_depth": int(limits.max_depth),
            "deadline_seconds": int(limits.deadline_seconds),
        },
        "settled_tokens": total_tokens,
        "settled_cost_minor": total_cost,
        "remaining_tokens": int(limits.total_tokens) - total_tokens,
        "task_count": len(tasks),
        "tasks": task_rows,
        "total_attempts": total_attempts,
        "total_effects": total_effects,
        "total_messages": total_messages,
        "outbox_pending": outbox,
        "boundaries": boundaries,
    }


def _tree_lines(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Nest flat task rows into a tree (roots first, children nested)."""
    by_id = {row["id"]: row for row in tasks}
    children: dict[str | None, list[dict[str, Any]]] = {}
    for row in tasks:
        parent = row["parent_id"]
        if parent is not None and parent not in by_id:
            parent = None
        children.setdefault(parent, []).append(row)
    ordered: list[dict[str, Any]] = []

    def walk(row: dict[str, Any], depth: int) -> None:
        ordered.append({**row, "tree_depth": depth})
        for child in children.get(row["id"], []):
            walk(child, depth + 1)

    for root in children.get(None, []):
        walk(root, 0)
    seen = {row["id"] for row in ordered}
    for row in tasks:
        if row["id"] not in seen:
            walk(row, 0)
    return ordered


def render_run_report(data: dict[str, Any]) -> str:
    """Render collected report ``data`` as a self-contained HTML page."""
    esc = html.escape
    limits = data["limits"]
    lines: list[str] = []
    lines.append("<!DOCTYPE html>")
    lines.append("<html lang=\"en\"><head><meta charset=\"utf-8\">")
    lines.append(f"<title>Swarm run {esc(data['run_id'])}</title>")
    lines.append(
        "<style>"
        "body{font-family:system-ui,sans-serif;max-width:960px;margin:2em auto;"
        "padding:0 1em;color:#222}table{border-collapse:collapse;width:100%}"
        "th,td{border:1px solid #ccc;padding:4px 8px;text-align:left;"
        "font-size:14px}th{background:#f0f0f0}code{font-size:13px}"
        ".ok{color:#0a6b0a}.bad{color:#a00}h2{margin-top:1.5em}"
        "</style></head><body>"
    )
    lines.append(f"<h1>Swarm run {esc(data['run_id'])}</h1>")
    lines.append(
        f"<p>tenant: <code>{esc(data['tenant'])}</code> &nbsp; "
        f"principal: <code>{esc(data['principal'])}</code> &nbsp; "
        f"root task: <code>{esc(str(data['root_task_id']))}</code></p>"
    )
    lines.append("<h2>Budget</h2>")
    snapshot = data.get("registry_snapshot")
    if isinstance(snapshot, dict):
        lines.append("<h2>Registry snapshot</h2>")
        if "error" in snapshot:
            lines.append(
                f"<p>Snapshot {esc(str(snapshot.get('path')))} could not be "
                f"read: {esc(str(snapshot['error']))}</p>"
            )
        else:
            lines.append(
                f"<p>{esc(str(snapshot.get('path')))}: "
                f"{snapshot.get('registrations')} registration(s).</p>"
            )
    lines.append("<table><tr><th>Limit</th><th>Value</th></tr>")
    for key in (
        "total_tokens",
        "total_cost_minor",
        "max_descendants",
        "max_active_executions",
        "max_depth",
        "deadline_seconds",
    ):
        lines.append(f"<tr><td>{esc(key)}</td><td>{limits[key]}</td></tr>")
    lines.append(
        f"<tr><td>settled tokens</td><td>{data['settled_tokens']}</td></tr>"
    )
    lines.append(
        f"<tr><td>settled cost (minor)</td><td>{data['settled_cost_minor']}</td></tr>"
    )
    lines.append(
        f"<tr><td>remaining tokens</td><td>{data['remaining_tokens']}</td></tr>"
    )
    lines.append("</table>")
    lines.append(f"<h2>Task tree ({data['task_count']} tasks)</h2>")
    lines.append(
        "<table><tr><th>Task</th><th>State</th><th>Definition</th>"
        "<th>Depth</th><th>Attempts</th><th>Tokens</th>"
        "<th>Checkpoint</th></tr>"
    )
    for row in _tree_lines(data["tasks"]):
        indent = "&nbsp;&nbsp;" * int(row["tree_depth"])
        lines.append(
            f"<tr><td>{indent}<code>{esc(row['id'])}</code></td>"
            f"<td>{esc(row['state'])}</td>"
            f"<td><code>{esc(row['definition'])}</code></td>"
            f"<td>{row['depth']}</td><td>{row['attempts']}</td>"
            f"<td>{row['tokens']}</td>"
            f"<td>{'yes' if row['has_checkpoint'] else 'no'}</td></tr>"
        )
    lines.append("</table>")
    lines.append("<h2>Effects</h2>")
    effect_rows = [
        (row["id"], effect)
        for row in data["tasks"]
        for effect in row["effects"]
    ]
    if effect_rows:
        lines.append(
            "<table><tr><th>Task</th><th>Operation</th><th>Status</th>"
            "<th>Destination</th></tr>"
        )
        for task_id, effect in effect_rows:
            lines.append(
                f"<tr><td><code>{esc(task_id)}</code></td>"
                f"<td><code>{esc(effect['operation_id'])}</code></td>"
                f"<td>{esc(effect['status'])}</td>"
                f"<td><code>{esc(effect['destination'])}</code></td></tr>"
            )
        lines.append("</table>")
    else:
        lines.append("<p>No effect intents recorded for this run.</p>")
    lines.append("<h2>Mailboxes</h2>")
    message_rows = [
        (row["id"], message)
        for row in data["tasks"]
        for message in row["messages"]
    ]
    if message_rows:
        lines.append(
            "<table><tr><th>Task</th><th>Message</th><th>Kind</th>"
            "<th>Sender</th><th>Sequence</th></tr>"
        )
        for task_id, message in message_rows:
            lines.append(
                f"<tr><td><code>{esc(task_id)}</code></td>"
                f"<td><code>{esc(message['message_id'])}</code></td>"
                f"<td>{esc(message['kind'])}</td>"
                f"<td><code>{esc(message['sender'])}</code></td>"
                f"<td>{message['sequence']}</td></tr>"
            )
        lines.append("</table>")
    else:
        lines.append("<p>No mailbox messages recorded for this run.</p>")
    lines.append(
        f"<h2>Checkpoints</h2><p>{data['total_attempts']} attempt(s); "
        f"checkpoints present on "
        f"{sum(1 for row in data['tasks'] if row['has_checkpoint'])} task(s).</p>"
    )
    for row in data["tasks"]:
        if row["has_checkpoint"]:
            keys = ", ".join(esc(key) for key in row["checkpoint_keys"])
            lines.append(
                f"<p><code>{esc(row['id'])}</code>: {keys}</p>"
            )
    lines.append("<h2>Pending outbox</h2>")
    if data["outbox_pending"]:
        lines.append("<ul>")
        for item in data["outbox_pending"]:
            lines.append(
                f"<li><code>{esc(item['message_id'])}</code> "
                f"task <code>{esc(item['task_id'])}</code> "
                f"kind {esc(item['kind'])}</li>"
            )
        lines.append("</ul>")
    else:
        lines.append("<p>Outbox empty — nothing undelivered.</p>")
    lines.append("<h2>Enforcement boundaries</h2>")
    lines.append("<table><tr><th>Boundary</th><th>Control</th><th>Evidence</th></tr>")
    for boundary in data["boundaries"]:
        cls = "ok" if boundary["exercised"] else ""
        lines.append(
            f"<tr><td>{esc(boundary['name'])}</td>"
            f"<td>{esc(boundary['description'])}</td>"
            f"<td class=\"{cls}\">{esc(boundary['evidence'])}</td></tr>"
        )
    lines.append("</table>")
    lines.append("</body></html>")
    return "\n".join(lines) + "\n"


def generate_run_report(
    store: Any,
    run_id: str,
    output_path: str | Path,
    *,
    registry_snapshot: str | Path | None = None,
) -> Path:
    """Collect a run from ``store`` and write its HTML report.

    ``registry_snapshot`` (a path to a ``Registry.dump_snapshot`` file)
    is accepted for future Studio views that join lease state; it is
    currently recorded in the report only when supplied and readable,
    and never required. Returns the written path.
    """
    data = collect_run_report(store, run_id)
    if registry_snapshot is not None:
        try:
            from pyagent_swarm.registry import load_registry_snapshot

            entries = load_registry_snapshot(registry_snapshot)
            data["registry_snapshot"] = {
                "path": str(registry_snapshot),
                "registrations": len(entries),
            }
        except Exception as exc:  # snapshot is advisory, never fatal
            data["registry_snapshot"] = {
                "path": str(registry_snapshot),
                "error": str(exc),
            }
    text = render_run_report(data)
    path = Path(output_path)
    if path.parent != Path("."):
        path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
