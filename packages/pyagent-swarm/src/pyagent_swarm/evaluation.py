"""Controlled-budget evaluation comparisons (plan §17, Phase 6).

Runs the same recursive-research workload under one fixed token
budget in three configurations — single-agent, flat-team, recursive —
using the deterministic :class:`~pyagent_swarm.backends.native.MockModelDriver`
(no API keys, no network) and reports measured totals: model tokens,
tasks created, wall-clock time, success/failure.

How tokens are measured: handler-driven work reports zero usage in
usage receipts (the native backend settles handler usage as zero —
see :mod:`pyagent_swarm.backends.native`), so each agent's model work
is done through the shared driver explicitly and counted there by
:class:`CountingDriver`. Token counts use the same ``chars // 4``
estimator the native driver uses for receipts, so the numbers are
directly comparable to receipt accounting. The budget itself is the
run's ``RunLimits.total_tokens`` and is enforced by the runtime's
allocation ledger on every spawn reservation — a configuration that
exceeded it would raise :class:`~pyagent_swarm.contracts.BudgetError`
instead of completing.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pyagent_swarm.backends.native import MockModelDriver
from pyagent_swarm.contracts import (
    AgentDefinition,
    ChildLimits,
    RunLimits,
    Task,
    TaskSpec,
)
from pyagent_swarm.runtime import SwarmRuntime
from pyagent_swarm.storage import InMemoryRunStore

if TYPE_CHECKING:
    from pyagent_swarm.context import ChildContext

__all__ = [
    "BUDGET_TOKENS",
    "CORPUS",
    "QUESTION",
    "ComparisonResult",
    "CountingDriver",
    "render_comparison_markdown",
    "run_comparison",
    "run_configuration",
    "write_comparison_results",
]

#: The fixed token budget every configuration runs under.
BUDGET_TOKENS = 10_000

#: The workload question, identical for every configuration.
QUESTION = "Compare approaches to recursive delegation."

#: Fixed research corpus every agent works from (deterministic text,
#: so token counts are reproducible run to run).
CORPUS = (
    "Recursive delegation bounds depth, descendants, and budgets so a "
    "run cannot grow without limit. Admission precedes execution: a "
    "child is spawned only after depth, descendant count, deadline, "
    "and permission checks pass. Budgets are hierarchical: one ledger "
    "per run, settled plus reserved never exceeding the root allocation. "
    "Protocols validate outputs before a task may complete. "
    "Idempotency keys make re-delivery safe. "
)

#: Per-child token reservation for spawned researchers.
CHILD_TOKENS = 2_000

#: Model steps the single agent performs (draft, expand, finalise).
SINGLE_AGENT_STEPS = 3


@dataclass
class ComparisonResult:
    """Measured outcome of one configuration."""

    configuration: str
    status: str
    tokens_input: int
    tokens_output: int
    model_steps: int
    tasks_created: int
    max_depth: int
    wall_seconds: float
    budget_tokens: int = BUDGET_TOKENS

    @property
    def tokens_total(self) -> int:
        return self.tokens_input + self.tokens_output

    @property
    def within_budget(self) -> bool:
        return self.tokens_total <= self.budget_tokens


class CountingDriver:
    """Wraps a model driver and accumulates its reported usage.

    Thread-safe: handlers run on the runtime's worker pool, so steps
    from several tasks may land concurrently.
    """

    def __init__(self, responses: list[str] | None = None) -> None:
        self._driver = MockModelDriver(responses=responses)
        self.model = self._driver.model
        self.supports_tools = self._driver.supports_tools
        self._lock = threading.Lock()
        self.steps = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def step(
        self, state: dict[str, Any], tools: list[str], limits: dict[str, Any]
    ) -> Any:
        turn = self._driver.step(state, tools, limits)
        with self._lock:
            self.steps += 1
            self.input_tokens += int(turn.usage.get("input_tokens", 0))
            self.output_tokens += int(turn.usage.get("output_tokens", 0))
        return turn


def _model_step(
    driver: CountingDriver,
    instructions: str,
    question: str,
    extra: str = "",
) -> str:
    """One measured model step; returns the model's text."""
    messages = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": question + extra},
    ]
    return str(driver.step({"messages": messages}, ["search", "fetch"], {}).text)


def _definition(name: str, instructions: str) -> AgentDefinition:
    return AgentDefinition.create(
        namespace="swarm",
        name=name,
        version="1.0.0",
        backend="native",
        instructions=instructions,
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )


def _researcher_handler(
    runtime: SwarmRuntime,
    researcher: AgentDefinition,
    driver: CountingDriver,
) -> Any:
    """A researcher: one model step on its slice, then a grandchild while depth < 2."""

    def handler(context: ChildContext, task: Task) -> dict[str, Any]:
        question = str((context.task_input or {}).get("question", ""))
        note = _model_step(
            driver, "Research the question and cite sources.", question, CORPUS
        )
        if task.depth < 2:
            session = runtime.session_for(task)
            handle = session.spawn(
                researcher,
                TaskSpec(
                    input={"question": question},
                    protocol="research-report/v1",
                ),
                limits=ChildLimits(max_tokens=CHILD_TOKENS),
            )
            results = session.wait([handle], mode="all", timeout=60)
            child = results[0].summary if results else "no result"
            return {
                "summary": f"Researched (depth {task.depth}): {note} | {child}",
                "sources": ["https://example.org/recursive-delegation"],
            }
        return {
            "summary": f"Leaf research (depth {task.depth}): {note}",
            "sources": ["https://example.org/recursive-delegation"],
        }

    return handler


def _build_runtime(
    configuration: str, driver: CountingDriver
) -> tuple[SwarmRuntime, InMemoryRunStore]:
    """Build a runtime for ``configuration`` sharing one counting driver."""
    store = InMemoryRunStore()
    limits = RunLimits(
        total_tokens=BUDGET_TOKENS,
        max_descendants=12,
        max_active_executions=4,
        max_attempts_per_task=2,
        max_depth=3,
        deadline_seconds=120,
    )
    runtime = SwarmRuntime(store=store, limits=limits)
    coordinator = _definition(
        "coordinator", "Coordinate research: spawn researchers, wait, summarise."
    )
    researcher = _definition(
        "researcher", "Research a question, delegating one level deeper if useful."
    )
    if configuration == "single-agent":
        def coordinator_handler(context: ChildContext, task: Task) -> dict[str, Any]:
            question = str((context.task_input or {}).get("question", ""))
            draft = _model_step(driver, coordinator.instructions, question, CORPUS)
            expanded = _model_step(
                driver, coordinator.instructions, question, CORPUS + draft
            )
            final = _model_step(
                driver, coordinator.instructions, question, CORPUS + expanded
            )
            return {
                "summary": f"Single-agent research: {final}",
                "sources": ["https://example.org/recursive-delegation"],
            }

        runtime.register_definition(coordinator, handler=coordinator_handler)
    elif configuration == "flat-team":
        def flat_coordinator(context: ChildContext, task: Task) -> dict[str, Any]:
            question = str((context.task_input or {}).get("question", ""))
            session = runtime.session_for(task)
            handles = []
            for index in range(3):
                handles.append(
                    session.spawn(
                        researcher,
                        TaskSpec(
                            input={"question": f"{question} (slice {index + 1}/3)"},
                            protocol="research-report/v1",
                        ),
                        limits=ChildLimits(max_tokens=CHILD_TOKENS),
                        idempotency_key=f"flat-{index}",
                    )
                )
            results = session.wait(handles, mode="all", timeout=60)
            combined = " | ".join(r.summary for r in results)
            aggregate = _model_step(
                driver, coordinator.instructions, question, CORPUS + combined
            )
            return {
                "summary": f"Flat-team research: {aggregate}",
                "sources": ["https://example.org/recursive-delegation"],
            }

        def flat_researcher(context: ChildContext, task: Task) -> dict[str, Any]:
            question = str((context.task_input or {}).get("question", ""))
            note = _model_step(
                driver, "Research the question and cite sources.", question, CORPUS
            )
            return {
                "summary": f"Researcher note: {note}",
                "sources": ["https://example.org/recursive-delegation"],
            }

        runtime.register_definition(coordinator, handler=flat_coordinator)
        runtime.register_definition(researcher, handler=flat_researcher)
    elif configuration == "recursive":
        def recursive_coordinator(context: ChildContext, task: Task) -> dict[str, Any]:
            question = str((context.task_input or {}).get("question", ""))
            session = runtime.session_for(task)
            handle = session.spawn(
                researcher,
                TaskSpec(
                    input={"question": question},
                    protocol="research-report/v1",
                ),
                limits=ChildLimits(max_tokens=CHILD_TOKENS),
                idempotency_key="recursive-1",
            )
            results = session.wait([handle], mode="all", timeout=60)
            child = results[0].summary if results else "no result"
            aggregate = _model_step(
                driver, coordinator.instructions, question, CORPUS + child
            )
            return {
                "summary": f"Coordinated research: {aggregate}",
                "sources": ["https://example.org/recursive-delegation"],
            }

        runtime.register_definition(coordinator, handler=recursive_coordinator)
        runtime.register_definition(
            researcher,
            handler=_researcher_handler(runtime, researcher, driver),
        )
    else:
        raise ValueError(f"unknown configuration: {configuration}")
    return runtime, store


def run_configuration(configuration: str) -> ComparisonResult:
    """Run one configuration once and return its measured outcome."""
    driver = CountingDriver(
        responses=[
            "Mock model response: delegation needs bounded depth and budgets.",
            "Mock model response: admission must precede execution.",
            "Mock model response: budgets are hierarchical per run.",
        ]
    )
    runtime, store = _build_runtime(configuration, driver)
    started = time.perf_counter()
    result = runtime.run(
        workflow=f"comparison-{configuration}",
        input={"question": QUESTION},
        idempotency_key=f"comparison-{configuration}",
    )
    wall_seconds = time.perf_counter() - started
    root = runtime.get_task(result.task_id)
    run_id = root.run_id if root is not None else ""
    tasks = store.list_tasks(run_id) if run_id else []
    max_depth = max((int(t.depth) for t in tasks), default=0)
    return ComparisonResult(
        configuration=configuration,
        status=result.status.value
        if hasattr(result.status, "value")
        else str(result.status),
        tokens_input=driver.input_tokens,
        tokens_output=driver.output_tokens,
        model_steps=driver.steps,
        tasks_created=len(tasks),
        max_depth=max_depth,
        wall_seconds=wall_seconds,
    )


def run_comparison() -> list[ComparisonResult]:
    """Run all three configurations in order; return measured results."""
    return [
        run_configuration("single-agent"),
        run_configuration("flat-team"),
        run_configuration("recursive"),
    ]


def render_comparison_markdown(
    results: list[ComparisonResult],
    *,
    budget_tokens: int = BUDGET_TOKENS,
) -> str:
    """Render measured results as the evaluation-results doc page."""
    lines = [
        "# Controlled-budget comparison — measured results",
        "",
        "Same workload in three configurations, one fixed token budget, "
        "measured on this VM with the deterministic mock model driver "
        "(`MockModelDriver`, no API keys, no network). The workload is "
        "the recursive-research question "
        f"“{QUESTION}” over a fixed corpus; every agent does its model "
        "work through the shared driver, counted by `CountingDriver` "
        "with the same `chars // 4` estimator the native driver uses "
        "for usage receipts.",
        "",
        f"- Fixed budget: **{budget_tokens} tokens** "
        f"(`RunLimits.total_tokens`), enforced by the runtime's "
        "allocation ledger on every spawn reservation "
        f"({CHILD_TOKENS} tokens reserved per spawned child).",
        "- Workload: one question, one fixed corpus, identical for all "
        "three configurations.",
        "- Model: `MockModelDriver` with three canned responses, cycled "
        "in order; each agent step is one driver step.",
        "- Measurement: tokens counted at the driver (handler work "
        "settles zero usage in receipts — see the method note below); "
        "tasks counted from the store; wall-clock measured with "
        "`time.perf_counter` around `SwarmRuntime.run`.",
        "",
        "| Configuration | Status | Input tokens | Output tokens | "
        "Total tokens | Model steps | Tasks created | Max depth | "
        "Wall-clock (s) | Within budget |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for result in results:
        lines.append(
            f"| {result.configuration} | {result.status} | "
            f"{result.tokens_input} | {result.tokens_output} | "
            f"{result.tokens_total} | {result.model_steps} | "
            f"{result.tasks_created} | {result.max_depth} | "
            f"{result.wall_seconds:.3f} | "
            f"{'yes' if result.within_budget else 'NO'} |"
        )
    lines.extend(
        [
            "",
            "## What the numbers say",
            "",
        ]
    )
    by_name = {r.configuration: r for r in results}
    single = by_name.get("single-agent")
    flat = by_name.get("flat-team")
    recursive = by_name.get("recursive")
    if single and flat and recursive:
        lines.append(
            f"- Single-agent is cheapest ({single.tokens_total} tokens, "
            f"{single.tasks_created} task): no delegation overhead, but "
            "no parallel or recursive work either — the whole answer "
            "comes from one agent's three steps."
        )
        lines.append(
            f"- Flat-team costs {flat.tokens_total - single.tokens_total} "
            f"tokens more than single-agent for {flat.tasks_created} tasks: "
            "three researchers each read the corpus, plus one "
            "aggregation step over their combined notes."
        )
        lines.append(
            f"- Recursive costs {recursive.tokens_total} tokens for "
            f"{recursive.tasks_created} tasks at depth "
            f"{recursive.max_depth}: only "
            f"{recursive.tokens_total - single.tokens_total} more than "
            "single-agent, because the notes passed up the chain are "
            "short — the extra level's context cost grows with note "
            "length, so this gap widens on longer work."
        )
        lines.append(
            "- Wall-clock times are dominated by test-VM scheduling, not "
            "model work (the mock driver returns instantly); they are "
            "reported for completeness, not as a performance claim."
        )
    lines.extend(
        [
            "",
            "## Method note — why receipts show zero",
            "",
            "Handlers run as trusted in-process code and the native "
            "backend settles handler usage as zero; only driver-driven "
            "tasks produce receipt tokens. The comparison therefore "
            "counts tokens at the driver, where the model work actually "
            "happens. The budget is still enforced by the ledger: each "
            "spawn reserves its child's `max_tokens`, so a run whose "
            "reservations exceeded the budget would fail admission "
            "with `BudgetError` before any work ran.",
            "",
            "## Limits of this measurement",
            "",
            "- The mock driver returns instantly and charges `chars // 4`; "
            "a real provider model would charge its own tokenizer and "
            "add network latency, so absolute token counts and "
            "wall-clock times do not transfer to production.",
            "- The corpus is short and fixed; a larger corpus would grow "
            "the recursive configuration's cost faster than the "
            "flat-team's, because each level re-reads accumulated "
            "context.",
            "- One run per configuration: no variance is reported. "
            "Re-run with `tests/test_evaluation_comparison.py` to "
            "reproduce; token counts are deterministic, wall-clock is not.",
            "",
        ]
    )
    return "\n".join(lines)


def write_comparison_results(
    output_path: str | Path,
    results: list[ComparisonResult] | None = None,
) -> list[ComparisonResult]:
    """Run the comparison and write the results Markdown file."""
    measured = results if results is not None else run_comparison()
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_comparison_markdown(measured), encoding="utf-8"
    )
    return measured
