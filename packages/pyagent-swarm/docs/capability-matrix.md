# Capability matrix

What is enforced, what is refused by design, and what is not yet
validated. Written from the measured results
([evaluation-results](evaluation-results.md), the Phase 6
evaluation suites in `tests/test_evaluation_*.py`) and
`OPEN_ITEMS.md` — not from the plan's aspirations. Anything marked
"not validated" is a fact about this build, not a roadmap promise.

## Enforced (tested)

| Capability | Mechanism | Evidence |
|---|---|---|
| Admission: depth, descendants, deadline, permissions | `PolicyEngine` on the only spawn path | `tests/test_policy.py`, `tests/test_runtime.py` |
| Budget: `settled + reserved <= root` | `AllocationLedger`, checked on every mutation; Postgres advisory-lock reservations | `tests/test_policy.py`; live: 5 connections × 300 tokens vs 1000-token root → exactly 3 succeed, 900 reserved |
| Protocol validation of outputs | `validate_result` before completion; invalid output fails the task | `tests/test_evaluation_conformance.py` |
| Protocol state machines + completion gates | `ProtocolStateMachine`; completion needs evidence | `tests/test_evaluation_conformance.py` |
| Lifecycle fencing + version checks | `TaskLifecycle`; stale token / wrong version refused | `tests/test_evaluation_conformance.py` |
| Mailbox peer policy | `PeerGrant` required for non-parent/child; revocable, expirable | `tests/test_evaluation_security.py` |
| Duplicate delivery safety | Exact duplicate dropped; same id + different payload → `IdempotencyConflict` | `tests/test_evaluation_fault.py` |
| Duplicate spawn / run safety | Idempotency keys return the existing handle; different input → conflict | `tests/test_evaluation_fault.py` |
| Effects: no silent repeat | Second dispatch refused; unknown outcome → `IN_DOUBT`, never auto-retried | `tests/test_evaluation_fault.py`, `tests/test_effects.py` |
| Cancellation confirmed only on proof | `CancellationManager`: worker-ack / fencing / termination proof | `tests/test_evaluation_conformance.py` (Phase 3 gate) |
| Credential brokerage + scrubbing | `GatewayCredentialBroker`; secrets scrubbed from results, absent from audit logs | `tests/test_evaluation_security.py` |
| Egress allowlist + audited denials | `EgressGate`; subdomains not implicitly allowed | `tests/test_evaluation_security.py` |
| Registry admission | HMAC-SHA256 bootstrap tokens, single-use, short-lived; forged/expired/replayed/wrong-tenant rejected | `tests/test_evaluation_security.py` |
| Cross-tenant discovery | Discovery is tenant-scoped; other tenants see nothing | `tests/test_evaluation_security.py` |
| A2A version pin + HMAC auth | Version `0.3.0` only; wrong secret → 401; unconfigured client refuses | `tests/test_evaluation_compatibility.py`, `tests/test_evaluation_security.py` |
| MCP version negotiation + task-bound auth | `2025-06-18` (also `2024-11-05`); unauthorized tool refused; credentials never returned | `tests/test_evaluation_compatibility.py`, `tests/test_evaluation_security.py` |
| Deep Agents governance | Default subagent disabled; only `swarm_spawn`; writes denied; usage dedup; checkpoint resume; mixed native dispatch | `tests/test_deepagents.py`, `tests/test_evaluation_compatibility.py` |
| SQLite ↔ Postgres equivalence | Same workload, same task/attempt/receipt counts | `tests/test_evaluation_compatibility.py` |
| Migrations + rollback | 001–004 apply; rollback of 004 keeps data; full teardown + re-apply restores the store | `tests/test_rollout_rehearsal.py` |
| Retention preservation | Receipts, `IN_DOUBT` effects, unconfirmed cancellations, pending outbox never deleted | `tests/test_workers.py` (retention), runbook |

## Refused by design (not a gap)

| Refusal | Diagnostic |
|---|---|
| Async Deep Agents subagents (no Agent Protocol server) | `SPAWN_CONTROL_UNSUPPORTED` |
| Custom Deep Agents subagent specs | `SPAWN_CONTROL_UNSUPPORTED` |
| Deep Agents filesystem writes | denied by harness permissions |
| Deep Agents version other than `0.7.44` | `SPAWN_CONTROL_UNSUPPORTED` |
| A2A version other than `0.3.0` | `A2AVersionMismatchError` |
| MCP version outside `2025-06-18` / `2024-11-05` | `MCPVersionMismatchError` |
| Remote delegation without secret / URL | `A2A_UNSUPPORTED` |
| `SwarmSession.delegate` to a non-local registration | `AdmissionError` ("remote delegation not enabled in Phase 1") |
| Second dispatch of a non-`FAILED` effect | `EffectInDoubtError` |
| Cancellation confirmation without proof | `UnconfirmedCancellationError` |

## Not validated live (honest limits)

| Limitation | What would close it |
|---|---|
| Real provider models for Deep Agents (all runs use the fake model; `price_minor` is always 0 for Deep Agents runs) | A run against a real provider model with usage receipts checked |
| Multi-host worker deployment (leasing/fencing exercised on one server only) | A two-host run |
| TLS on the A2A transport (plain HTTP; loopback / trusted network unless a reverse proxy terminates TLS) | TLS termination configured and tested |
| Exactly-once remote execution across an A2A server restart (in-memory server loses in-flight tasks) | Server-side state backed by the Phase 3 `RunStore` |
| Cross-process / cross-restart Deep Agents reconcile | A restart-then-reconcile run |
| Postgres retention ageing of attempts / messages / checkpoints (their JSONB payloads carry no `created_at`) | A schema decision (add timestamps, or accept preserve-forever) |
| Container / cgroup profile (supervised workers use subprocess rlimits + egress allowlist only) | A container/cgroup profile |
| Definition tools materialised as real agent tools (declared tools are permission names today) | Materialisation follow-up |
| `SwarmSession.delegate` remote wiring (remote delegation goes through `RemoteAgentClient` directly) | Wiring follow-up |
| Deep Agents harness-profile scope (one governance profile per model-provider key per process) | SDK support or a profile-per-process design |
| Retention schedule (the job exists; no schedule chosen) | A Saby decision |
| PyPI publication (`pyagent-swarm` appeared free Dec 2, 2026 — re-check before publishing; `publish.yml` has no Swarm step yet) | A Saby go-ahead + trusted-publisher registration |

## Measured numbers (this build)

Controlled-budget comparison, fixed 10,000-token budget, mock
model driver — see
[evaluation-results](evaluation-results.md) for method and full
table:

| Configuration | Tokens | Tasks | Max depth |
|---|---|---|---|
| single-agent | 459 | 1 | 0 |
| flat-team | 629 | 4 | 1 |
| recursive | 463 | 3 | 2 |

All three succeeded within the fixed 10,000-token budget. Wall-clock
is test-VM scheduling and varies run to run — see the latest run in
`evaluation-results.md`, not a performance claim; the mock driver
returns instantly. Full suite: 443 tests passing, 10 skipped (doc
pages with no Python blocks); `mypy --strict` on `src/pyagent_swarm`
0 errors; `ruff check` (repo rule set) clean.
