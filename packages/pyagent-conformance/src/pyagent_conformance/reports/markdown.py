"""A report for a person to read: a pull request comment, a CI summary, a file in a repo.

Only what the report already says is printed: verdicts and their messages.
Never raw outputs or payloads, which the report does not hold.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyagent_conformance.reports.text import STATUS_ORDER, clean

if TYPE_CHECKING:
    from pyagent_conformance.models import ConformanceReport

_MARK = {
    "pass": "✅ pass",
    "fail": "❌ fail",
    "error": "⚠️ error",
    "warn": "🟡 warn",
    "skip": "⏭ skip",
}


def _cell(text: str) -> str:
    return clean(text).replace("|", "\\|")


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return lines


def report_markdown(report: ConformanceReport) -> str:
    """The report as Markdown, worst results first."""
    s = report.summary
    title = report.scenario.title or report.scenario.scenario_id
    out = [
        f"# Conformance: {clean(title)}",
        "",
        f"Scenario `{report.scenario.scenario_id}` · digest `{report.scenario.digest}`",
        "",
        f"**{s.passed} passed, {s.failed} failed, {s.errored} errored, "
        f"{s.warned} warned, {s.skipped} skipped**",
        "",
        "## Runtimes",
        "",
        *_table(
            ("Runtime", "Version", "Judged", "Note"),
            [
                (a.name, a.version or "", "yes" if a.supported else "no", a.reason)
                for a in report.adapters
            ],
        ),
    ]

    ranked = sorted(
        report.assertions,
        key=lambda a: (STATUS_ORDER.index(a.status), a.code, a.adapter_name),
    )
    if ranked:
        out += [
            "",
            "## Assertions",
            "",
            *_table(
                ("Result", "Code", "Runtime", "Message"),
                [(_MARK[a.status], a.code, a.adapter_name, a.message) for a in ranked],
            ),
        ]

    if report.pairwise_comparisons:
        out += ["", "## Do the runtimes behave the same?", ""]
        out += _table(
            ("Pair", "Equivalent", "Differences"),
            [
                (
                    f"{c.left} ~ {c.right}",
                    "yes" if c.equivalent else "no",
                    "; ".join(f"{d.category}: {d.message}" for d in c.divergences),
                )
                for c in report.pairwise_comparisons
            ],
        )

    consensus = report.consensus
    if consensus is not None and (consensus.failed or consensus.unsupported):
        out += ["", "## Where runtimes disagree or lack evidence", ""]
        out += [
            f"- `{code}` failed for {', '.join(names)}" for code, names in consensus.failed.items()
        ]
        out += [
            f"- `{code}` could not be judged for {', '.join(names)} (evidence unavailable)"
            for code, names in consensus.unsupported.items()
        ]
    return "\n".join(out) + "\n"
