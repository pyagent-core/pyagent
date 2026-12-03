"""Phase 6 evaluation — controlled-budget comparison (plan §17).

Runs the same recursive-research workload under one fixed token
budget in three configurations and writes the measured numbers to
``docs/evaluation-results.md``. Token counts are deterministic (the
mock driver charges ``chars // 4`` on fixed text); wall-clock is
measured, not asserted exactly.
"""

from __future__ import annotations

from pathlib import Path

from pyagent_swarm.evaluation import (
    BUDGET_TOKENS,
    run_comparison,
    write_comparison_results,
)

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"
RESULTS_PATH = DOCS_DIR / "evaluation-results.md"


def test_comparison_all_configurations_succeed_within_budget():
    results = run_comparison()
    assert [r.configuration for r in results] == [
        "single-agent",
        "flat-team",
        "recursive",
    ]
    for result in results:
        assert result.status == "succeeded", result
        assert result.tokens_total > 0
        assert result.within_budget
        assert result.tokens_total <= BUDGET_TOKENS
        assert result.model_steps > 0
    by_name = {r.configuration: r for r in results}
    # Shape invariants of the workload, not of the numbers.
    assert by_name["single-agent"].tasks_created == 1
    assert by_name["flat-team"].tasks_created == 4
    assert by_name["recursive"].tasks_created == 3
    assert by_name["recursive"].max_depth == 2
    assert by_name["flat-team"].max_depth == 1
    assert by_name["single-agent"].max_depth == 0
    # Delegation costs tokens: more tasks means more model steps.
    assert (
        by_name["flat-team"].model_steps
        > by_name["single-agent"].model_steps
        >= by_name["recursive"].model_steps
    )


def test_comparison_results_file_contains_measured_numbers():
    """The results file is regenerated from a fresh run and holds its numbers."""
    results = write_comparison_results(RESULTS_PATH)
    text = RESULTS_PATH.read_text(encoding="utf-8")
    assert str(BUDGET_TOKENS) in text
    for result in results:
        assert result.configuration in text
        assert str(result.tokens_total) in text
        assert str(result.tasks_created) in text
        assert result.status in text
    # No placeholder language may survive into the results file.
    for banned in ("TODO", "TBD", "XXX", "placeholder"):
        assert banned not in text
