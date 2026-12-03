# Controlled-budget comparison — measured results

Same workload in three configurations, one fixed token budget, measured on this VM with the deterministic mock model driver (`MockModelDriver`, no API keys, no network). The workload is the recursive-research question “Compare approaches to recursive delegation.” over a fixed corpus; every agent does its model work through the shared driver, counted by `CountingDriver` with the same `chars // 4` estimator the native driver uses for usage receipts.

- Fixed budget: **10000 tokens** (`RunLimits.total_tokens`), enforced by the runtime's allocation ledger on every spawn reservation (2000 tokens reserved per spawned child).
- Workload: one question, one fixed corpus, identical for all three configurations.
- Model: `MockModelDriver` with three canned responses, cycled in order; each agent step is one driver step.
- Measurement: tokens counted at the driver (handler work settles zero usage in receipts — see the method note below); tasks counted from the store; wall-clock measured with `time.perf_counter` around `SwarmRuntime.run`.

| Configuration | Status | Input tokens | Output tokens | Total tokens | Model steps | Tasks created | Max depth | Wall-clock (s) | Within budget |
|---|---|---|---|---|---|---|---|---|---|
| single-agent | succeeded | 417 | 42 | 459 | 3 | 1 | 0 | 0.001 | yes |
| flat-team | succeeded | 571 | 58 | 629 | 4 | 4 | 1 | 0.003 | yes |
| recursive | succeeded | 421 | 42 | 463 | 3 | 3 | 2 | 0.003 | yes |

## What the numbers say

- Single-agent is cheapest (459 tokens, 1 task): no delegation overhead, but no parallel or recursive work either — the whole answer comes from one agent's three steps.
- Flat-team costs 170 tokens more than single-agent for 4 tasks: three researchers each read the corpus, plus one aggregation step over their combined notes.
- Recursive costs 463 tokens for 3 tasks at depth 2: only 4 more than single-agent, because the notes passed up the chain are short — the extra level's context cost grows with note length, so this gap widens on longer work.
- Wall-clock times are dominated by test-VM scheduling, not model work (the mock driver returns instantly); they are reported for completeness, not as a performance claim.

## Method note — why receipts show zero

Handlers run as trusted in-process code and the native backend settles handler usage as zero; only driver-driven tasks produce receipt tokens. The comparison therefore counts tokens at the driver, where the model work actually happens. The budget is still enforced by the ledger: each spawn reserves its child's `max_tokens`, so a run whose reservations exceeded the budget would fail admission with `BudgetError` before any work ran.

## Limits of this measurement

- The mock driver returns instantly and charges `chars // 4`; a real provider model would charge its own tokenizer and add network latency, so absolute token counts and wall-clock times do not transfer to production.
- The corpus is short and fixed; a larger corpus would grow the recursive configuration's cost faster than the flat-team's, because each level re-reads accumulated context.
- One run per configuration: no variance is reported. Re-run with `tests/test_evaluation_comparison.py` to reproduce; token counts are deterministic, wall-clock is not.
