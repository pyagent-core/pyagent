# Deployment

## Profiles

### Local development (single process)

- Store: `InMemoryRunStore` or `SqliteRunStore` (a file).
- Backend: `NativeBackend` with registered handlers or
  `MockModelDriver`; `DeepAgentsBackend` with the fake model for
  offline Deep Agents work.
- No registry needed: `SwarmRuntime` without a `registry` keeps
  Phase 1 behaviour (admission still enforced by the policy
  engine; registration checks are skipped).
- Run with the CLI: `pyagent-swarm run <spec> --store runs.db`.

### Supervised workers (one host, durable)

- Store: `PostgresRunStore` (migrations 001–004) or
  `SqliteRunStore` for a single-host deployment.
- Workers: `LeaseManager` with `PostgresLeaseStore` (or
  `InMemoryLeaseStore` for tests), `SupervisedWorkerProfile`
  (credential broker, rlimits, egress allowlist), `EffectTracker`
  for external effects, `CancellationManager` for confirmed
  cancellation.
- Retention: `RetentionJob` on a schedule (daily is the usual
  choice) — see [operations](operations.md). No schedule has
  been chosen for this project yet; that is a deployment
  decision, not a code gap.
- Recovery: `LeaseManager.recover_worker` after a crash; see
  [runbooks/recovery.md](runbooks/recovery.md).

### Federation (A2A + MCP)

- A2A server: `A2AServer(host, port, secret, card, handler)` —
  plain HTTP only. Terminate TLS at a reverse proxy; there is no
  in-process TLS. Provision the shared secret out of band to both
  deployments; there is no trust-on-first-use path.
- A2A client: `RemoteAgentClient(card, tenant, secret, base_url)` —
  version pinned to `0.3.0`; registration is HMAC-signed.
- MCP gateway: `MCPGateway(tenant, command, allowed_tools,
  credentials)` — one stdio server per gateway; tools are
  authorized per task per call; credentials are injected by the
  gateway and never returned to the caller.
- Limits that apply here: exactly-once remote execution across an
  A2A server restart is not validated (the in-memory server loses
  in-flight tasks); multi-host worker deployment is not validated.
  See [capability-matrix](capability-matrix.md).

## Configuration

| Setting | Where | Notes |
|---|---|---|
| Store | `--store` (CLI) or `SwarmRuntime(store=...)` | SQLite path or Postgres DSN |
| Postgres DSN | `PYAGENT_SWARM_PG_DSN` (tests/docs) or the `--store` DSN | Never written into code or docs; the test default is a local-only credential (see `OPEN_ITEMS.md` item 11) |
| Run limits | Spec file (`limits`) or `RunLimits` | `total_tokens`, `total_cost_minor`, `max_descendants`, `max_active_executions`, `max_depth`, `deadline_seconds` |
| Registry | `SwarmRuntime(registry=...)` | Required for registration checks on delegated definitions |
| Deep Agents model | `DeepAgentsBackend(model, ...)` | A real provider model needs its own credentials; the fake model needs none |

## What is not a deployment profile (yet)

- Multi-host worker deployment: leasing and fencing were exercised
  with concurrent connections to a single server only.
- Container / cgroup isolation: supervised workers use subprocess
  rlimits + egress allowlist only.
- A2A over TLS in-process: use a reverse proxy.
