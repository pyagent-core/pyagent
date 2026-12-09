# Phase 4 — Deep Agents integration

Phase 4 implements plan §14 (Deep Agents integration) and the §17
Phase 4 deliverables: a real `DeepAgentsBackend` against the pinned
SDK, governed delegation tools, explicit configuration of every
supported native delegation path, backend/control-store
reconciliation, backend conformance tests, and a native-to-Deep-Agents
interoperability example. Everything in this page describes code that
exists in `packages/pyagent-swarm` and is covered by
`tests/test_deepagents.py` (34 tests); the limitations at the end are
stated as limitations, not as features.

The Phase 0 delegation-control spike is closed by this phase. Its
measured results live in `examples/deepagents_interop/SPIKE.md` and
are re-runnable with
`PYTHONPATH=src python3 examples/deepagents_interop/spike.py`.

## Pinned versions

| Dependency | Pinned | Why |
| --- | --- | --- |
| `deepagents` | **`==0.7.44`** | Latest on PyPI at build time (re-checked 2026-12-02; the Dec 1, 2026 release has not moved). `DeepAgentsBackend` refuses any other installed version with `SPAWN_CONTROL_UNSUPPORTED` until its delegation controls are re-verified. |
| `langchain-core` | `==1.8.5` | Pulled in by `deepagents`; needed for the fake chat model in tests (`FakeMessagesListChatModel`). |
| `langgraph` | `==1.2.25` | Pulled in by `deepagents`; provides the checkpointer (`MemorySaver`). |

Exact `pyproject.toml` lines (for the coordinator — this phase does
not edit `pyproject.toml` itself):

```toml
[project.optional-dependencies]
deepagents = ["deepagents==0.7.44", "langchain-core==1.8.5"]
```

`DeepAgentsBackend.check()` reports availability without executing:
`{"installed", "version", "supported_range": "==0.7.44",
"diagnostic"}` — `diagnostic` is `None` when the pinned version is
installed, `deepagents_not_installed` when the extra is missing, and
`spawn_control_unsupported` for any other version.

## What the SDK actually does (read from the installed 0.7.44 source)

- `create_deep_agent` builds a LangGraph agent with a filesystem
  middleware (`read_file` / `write_file` / `edit_file` / `ls` / `glob` /
  `grep` / `delete`), a summarisation middleware, and — unless disabled
  — an auto-added `general-purpose` synchronous subagent exposed
  through a `task` tool. The `execute` tool only runs shell commands
  when the backend implements the sandbox protocol; the default
  `StateBackend` keeps files in ephemeral LangGraph state, so there is
  no real-disk or shell access by default.
- The default subagent is disabled **only through a harness profile**
  (`GeneralPurposeSubagentProfile(enabled=False)`); there is no
  `create_deep_agent` argument for it. The profile key is derived from
  the model instance's provider, so the backend derives the key from
  the model it is given. Registering under the wrong key silently
  misses — verified during the spike.
- Synchronous delegation is the `task` tool (`SubAgent` specs,
  `mode="isolated"` by default, `mode="fork"` for a fork that inherits
  the parent conversation). A forked subagent *does* receive a `task`
  tool, but the SDK's `_ForkTaskToolMiddleware` refuses recursive
  delegation at call time; an isolated subagent receives no `task`
  tool at all.
- Asynchronous delegation (`AsyncSubAgent`) needs a remote Agent
  Protocol server (LangGraph SDK) or a local ASGI transport behind an
  async entrypoint. There is no local, offline async path.
- Checkpointing is LangGraph checkpointing: pass a checkpointer and a
  stable `thread_id` and the run resumes from the last step.

## The backend — `src/pyagent_swarm/backends/deepagents.py`

`DeepAgentsBackend` (name `"deepagents"`, `AgentBackend` protocol)
advertises `spawn_admission`, `tool_admission`, `usage_accounting`,
`checkpoint_resume`, `cooperative_cancel`, and `execution_fencing`.
Worker termination is **not** claimed: in-process execution is
cooperative, so termination is the deployment's job.

### Construction

```text
DeepAgentsBackend(
    model,                      # BaseChatModel instance (or model spec string)
    delegate=None,              # DelegationHandler: swarm_spawn -> Swarm child
    native_backend=None,        # fallback for non-deepagents definitions
    on_event=None,              # (event_type, run_id, task_id, payload); pass EventBus.emit
    is_cancelled=None,          # (task_id) -> bool
    tools=None,                 # extra tools, given only to definitions that declare them
    max_model_calls=50,
    max_tool_calls=25,
    max_child_tokens=5000,
    checkpointer=None,          # default: in-memory MemorySaver
    permissions=None,           # default: deny all filesystem writes
)
```

Construction refuses (all with stable diagnostics, before any
execution):

- `deepagents` not installed → `DEEPAGENTS_NOT_INSTALLED`.
- Installed version is not `0.7.44` → `SPAWN_CONTROL_UNSUPPORTED`.
- Caller-supplied synchronous `subagents` → `SPAWN_CONTROL_UNSUPPORTED`.
- Caller-supplied `async_subagents` → `SPAWN_CONTROL_UNSUPPORTED`.
- No model → `SwarmError`.
- The model provider key cannot be determined (so the default
  subagent could not be disabled) → `SPAWN_CONTROL_UNSUPPORTED`.

At construction the backend registers a harness profile for the
model's provider key: general-purpose subagent disabled,
`excluded_tools={"execute", "task"}`. Registration merges with any
existing profile for the key.

### Delegation paths: what is governed, what is refused

| Path | State | Mechanism |
| --- | --- | --- |
| SDK default (`general-purpose` + `task`) | Disabled | Harness profile (`enabled=False`) + `task` excluded. A model calling `task` gets `Error: task is not available.` |
| Custom `SubAgent` spec | Refused | Constructor raises `SPAWN_CONTROL_UNSUPPORTED`. |
| Synchronous, governed (`swarm_spawn`) | Governed | The only delegation tool the agent sees. Each call goes through the injected `DelegationHandler` (the host wires it to `SwarmSession.spawn` + `wait`), so admission, permissions, and the ledger apply before the child runs. Without a wired delegate the tool answers with `SPAWN_CONTROL_UNSUPPORTED` instead of delegating. |
| Asynchronous (`AsyncSubAgent`) | Refused | Constructor raises `SPAWN_CONTROL_UNSUPPORTED`; no async tool (`start_async_task`, …) is registered, so a model calling one gets `start_async_task is not a valid tool`. |
| Nested, SDK-native (fork) | Refused by the SDK | `_ForkTaskToolMiddleware` answers a nested `task` call with "You are a subagent and cannot delegate to another subagent." (observed live; see `SPIKE.md`). |
| Nested, governed (via `swarm_spawn`) | Governed | Every level re-enters Swarm admission. Coordinator → researcher → leaf → grandchild runs at depths `[0, 1, 2, 3]` under one ledger; nesting past `max_depth` is refused by admission. |

### The `swarm_spawn` tool

The tool is bound to the current Swarm task through a `ContextVar`
(a plain thread-local does **not** work: the harness runs tools on
worker threads, but LangChain copies the caller's context into the
tool invocation — verified live). Signature:

```text
swarm_spawn(
    definition: str,            # "namespace/name@version"
    task_input: dict,           # JSON object for the child
    max_tokens: int = 5000,     # capped to the backend's max_child_tokens
    idempotency_key: str | None = None,
) -> str                        # child result as JSON
```

Refusals are returned as JSON (`{"error": ..., "diagnostic": ...}`)
the model can read; raising would abort the whole agent run instead
of letting it continue without the child. Admission failures
(`AdmissionError` / `BudgetError`) from the delegate propagate as
tool refusals with their diagnostic. The tool also enforces the
per-attempt tool-call cap itself.

### Filesystem tools

Writes are denied by a `FilesystemPermission` rule
(`mode="deny", operations=["write"], paths=["/**"]`), which also
covers `edit_file` and `delete`. Reads stay allowed against the
ephemeral `StateBackend`. The `execute` tool is excluded through the
harness profile (and would return an error without a sandbox backend
in any case).

### Model and tool admission, budgets

- Per-attempt caps (`max_model_calls`, `max_tool_calls`) are enforced
  while streaming the graph; exceeding one stops the run as
  `interrupted` with a budget error, resumable from the checkpoint.
- Every `swarm_spawn` call is capped to `max_child_tokens` before it
  reaches the delegate; the runtime then caps it again to the parent's
  remaining allocation and admits (or refuses) it through the ledger.
- Definitions whose `backend` is not `"deepagents"` are forwarded to
  the injected native backend, so one runtime runs native → Deep
  Agents → native recursion under a single ledger.
  `register_handler` forwards to the native backend, so
  `SwarmRuntime.register_definition` keeps working when the runtime's
  backend is this one.

### Usage, receipts, reconciliation

- Usage is computed once per attempt from the final message list:
  provider `usage_metadata` when the model reports it, otherwise the
  native driver's characters // 4 estimate (human/tool text as input,
  AI text as output). `price_minor` is always 0 — no pricing is
  configured.
- Exactly one usage receipt per attempt: the execution record stores
  `receipt_id = "rcpt-da-<attempt-id>"`, and a repeat `execute` for
  the same attempt returns the recorded result without re-running the
  model, so backend and Swarm instrumentation cannot charge the same
  call twice. A single `swarm.backend.deepagents.usage` event carries
  the receipt id.
- The mapping from local task/attempt IDs to backend identifiers is
  the execution record (`attempt_id`, `task_id`, `run_id`,
  `thread_id`, `checkpoint_ref`), reachable via
  `execution_record(attempt_id)`. The thread ID **is** the attempt ID,
  so the mapping is stable across retries. The same mapping is
  persisted on the `TaskAttempt` row by the runtime
  (`backend_id="deepagents"`,
  `checkpoint_ref="deepagents-thread:<attempt-id>"`).
- `reconcile(attempt_id)` returns the recorded `BackendResult` for a
  finished attempt without launching another execution; it returns
  `None` when there is nothing finished to reconcile. An interrupted
  attempt (cancellation or budget stop) is resumed from its
  checkpoint by calling `execute` again for the same attempt — the
  input is not re-appended, the child is not re-spawned, and the
  receipt id does not change.
- The agent's final text becomes the result `summary`. `sources` are
  the sources returned by delegated children plus URLs found in the
  final text (research-report/v1 needs at least one source, so a
  researcher that cites nothing fails validation — honestly, as a
  failed task).

### Events

Typed `swarm.backend.deepagents.*` events through the injected
`on_event` callback, whose `(event_type, run_id, task_id, payload)`
signature matches `EventBus.emit` (a host passes
`runtime.event_bus.emit` directly). Event emission never fails
execution.

| Event | When |
| --- | --- |
| `swarm.backend.deepagents.started` | Run starts (`attempt_id`, `thread_id`, `checkpoint_ref`, `resumed`) |
| `swarm.backend.deepagents.progress` | Each streamed graph step (`model_calls`, `tool_calls`, `messages`) |
| `swarm.backend.deepagents.delegated` | A `swarm_spawn` call succeeds (`definition_id`, `max_tokens`, `child_task_id`) |
| `swarm.backend.deepagents.usage` | Run ends (`receipt_id`, `usage`, `model_calls`, `tool_calls`) |
| `swarm.backend.deepagents.completed` | Run ends (`checkpoint_ref`, `status`, `error`) |
| `swarm.backend.deepagents.interrupted` | Budget stop (`reason`, `usage`) |
| `swarm.backend.deepagents.cancelled` | Cancellation (`usage`) |

Cancellation is cooperative: `is_cancelled(task_id)` is checked
before the run and after each streamed step. A cancelled run is
recorded `interrupted` with `error="cancelled"` and resumes from its
checkpoint when cancellation clears.

## Example — `examples/deepagents_interop/`

`run_example.py` runs native coordinator → Deep Agents researcher →
native leaf under one ledger with the fake model:

```bash
PYTHONPATH=src python3 examples/deepagents_interop/run_example.py
```

Expected output: `run status: succeeded`, a three-level task tree,
`ledger: settled 94 tokens, 2 descendants, invariant holds`, and the
`delegated` / `usage` / `completed` backend events. `spike.py`
re-runs the five delegation cases; `SPIKE.md` records the measured
results.

## Tests — `tests/test_deepagents.py`

34 tests, all offline with the fake model. They require the
`deepagents` extra and skip (via `pytest.importorskip`) without it.

- **Conformance**: the backend satisfies the `AgentBackend` protocol
  with the six capabilities above; `check()` reports the pinned
  version.
- **Refusals**: wrong version, missing SDK, missing model, subagent
  specs, async specs, and invalid caps all refuse with the stable
  diagnostics above.
- **Delegation**: `swarm_spawn` reaches the delegate with the parent
  task id, definition, input, and capped limits; child sources
  propagate; `BudgetError` / `AdmissionError` from the delegate are
  reported to the model; no delegate means a `SPAWN_CONTROL_UNSUPPORTED`
  tool refusal.
- **Closed paths**: `task` is not available, `execute` is not
  available, `write_file`/`delete` are permission-denied, `read_file`
  is allowed (state only), `start_async_task` is not a valid tool.
- **Usage dedup / reconciliation**: repeat `execute` for the same
  attempt does not re-run the model or re-spawn the child;
  `reconcile()` returns the recorded outcome; records survive the
  agent's context turnover with the same receipt id.
- **Cancellation / resume**: pre-start and mid-run cancellation both
  report `cancelled` and record `interrupted`; resuming the same
  attempt completes without re-spawning the child and keeps the
  receipt id.
- **Budgets**: model-call and tool-call caps stop the run as
  `interrupted`.
- **Runtime integration**: native → Deep Agents → native recursion
  succeeds with a three-level tree and a holding ledger invariant; a
  leaf that would exceed the run budget is refused and never created;
  nesting past `max_depth` is refused by admission.
- **Mixed dispatch**: non-deepagents definitions forward to the
  native backend; `register_handler` forwards too.

## Limitations (not validated live)

- **Real provider models.** All runs use the fake model. With a real
  model, usage comes from `usage_metadata` when reported; otherwise
  tokens are estimated as characters // 4. `price_minor` is always 0.
- **A remote Agent Protocol server.** The async path was not tested
  against a live server; it is refused, not validated.
- **Cross-process resume.** Execution records are in-memory per
  backend instance; the durable mapping rides on the `TaskAttempt`
  row (`backend_id` / `checkpoint_ref`). Reconciling across a backend
  restart from the store alone is not implemented.
- **Harness-profile scope.** The governance profile is registered
  process-wide for the model provider's key (the SDK's only switch
  for disabling the default subagent). A host sharing a process with
  other deep agents using the same provider key will also see the
  default subagent disabled for those agents.
- **Definition tools are not materialised.** A definition's declared
  `tools` are permission names, not tool implementations: the agent
  sees `swarm_spawn`, the read-only filesystem tools, and those
  host-provided `tools=` whose names the definition declares. A
  definition declaring e.g. `search` gets no such tool unless the
  host provides one named `search`.
- **Fake-model resume quirk.** Resuming a thread replays canned
  responses in order; a resumed run that replays a byte-identical
  tool call already executed in that thread is de-duplicated by the
  harness instead of re-executed. Tests use distinct call ids/args
  per scripted turn.
