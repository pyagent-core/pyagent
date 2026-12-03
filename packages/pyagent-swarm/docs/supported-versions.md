# Supported versions

Versions actually tested on this build (December 2026, this VM).
Anything not listed here was not tested — do not assume it works.

## Tested

| Component | Version tested | Notes |
|---|---|---|
| Python | 3.12.3 | The only Python version exercised |
| PostgreSQL | 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1) | Live server on localhost; test database `swarm_test` |
| `deepagents` | 0.7.44 | Pinned; any other installed version is refused with `SPAWN_CONTROL_UNSUPPORTED` |
| `langchain-core` | 1.8.5 | Deep Agents dependency |
| `langgraph` | 1.2.25 | Deep Agents dependency |
| `psycopg` | 3.3.9 (`psycopg[binary]`) | Postgres driver; `psycopg[binary]>=3.2,<3.4` in the `postgres` extra |
| PyYAML | 6.0.4 | `.yaml` spec files only |
| A2A (in-house) | 0.3.0 | Pinned; other versions refused |
| MCP (in-house) | 2025-06-18 negotiated; 2024-11-05 also supported | Other versions refused |
| pytest | 9.2.0 | Test runner |
| ruff | 0.17.6 | `ruff check` (repo rule set) clean |
| mypy | 2.4.1 | `mypy --strict` on `src/pyagent_swarm`: 0 errors |

## Not tested

- Any Python other than 3.12.3.
- Any PostgreSQL other than 16.15, and no hosted/managed Postgres.
- Any `deepagents` other than 0.7.44 (refused by design, not
  tested for compatibility).
- Any real provider model (all Deep Agents runs use the
  deterministic fake chat model; no API keys, no network).
- Any MCP server other than the shipped `mcp_server.py` fixture
  and the fake version-mismatch server in the compatibility suite.
- Any A2A server other than the in-process `A2AServer`.

## Limitations measured on this build

- Deep Agents runs report `price_minor` 0 always (fake model);
  real-model usage uses `usage_metadata` when reported, else
  `chars // 4`.
- The controlled-budget comparison used the mock driver
  (`chars // 4` tokens, instant responses): absolute token counts
  and wall-clock times do not transfer to a real provider.
  See [evaluation-results](evaluation-results.md).
- Postgres retention cannot age-delete attempts / messages /
  checkpoints: their JSONB payloads carry no `created_at`.
  They are preserved; ageing them needs a schema decision.
- The full limitation list is in the
  [capability matrix](capability-matrix.md) and `OPEN_ITEMS.md`.
