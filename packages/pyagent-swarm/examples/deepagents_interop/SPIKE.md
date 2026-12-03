# Deep Agents delegation-control spike — measured results

Closes the Phase 0 spike (plan §14, §17 Phase 0/Phase 4): each
delegation path the SDK offers was exercised against the real SDK
with a deterministic fake model — no API keys, no network — and the
outcome recorded here. Re-run it any time the pinned version changes:

```bash
PYTHONPATH=src python3 examples/deepagents_interop/spike.py
```

## Environment

| Item | Value |
| --- | --- |
| Date run | 2026-12-02 |
| `deepagents` (PyPI latest at build time, re-checked 2026-12-02) | **0.7.44** (released Dec 1, 2026; still latest) |
| `deepagents` pinned and tested | **0.7.44** (`==0.7.44`) |
| `langchain-core` | 1.8.5 |
| `langgraph` | 1.2.25 |
| Python | 3.12.3 |
| Model | `FakeMessagesListChatModel` + `bind_tools` shim (canned replies) |

PyPI re-check: the project page (crawled 2026-12-02 23:00 UTC) lists
release files for **deepagents 0.7.44** only — the Dec 1, 2026 release
has not moved.

## Results

| Path | Outcome | What happened |
| --- | --- | --- |
| **default** (SDK default `general-purpose` subagent) | PASS (disabled) | The backend registers a harness profile with `GeneralPurposeSubagentProfile(enabled=False)` and `excluded_tools={"execute", "task"}`. A model calling `task` gets `Error: task is not available.` No default subagent runs. |
| **custom** (caller-supplied `SubAgent` spec) | REFUSED | `DeepAgentsBackend(subagents=[...])` raises `UnsupportedCapabilityError` with `SPAWN_CONTROL_UNSUPPORTED` at construction. A caller-supplied `task` tool path can never be built. |
| **custom** (filesystem tools) | REFUSED (writes) / PASS (reads) | `write_file` returns `Error: permission denied for write on /notes.txt` (deny rule: `operations=["write"], paths=["/**"]`). `delete` is denied the same way. `read_file` stays allowed against the ephemeral `StateBackend` (a missing file reports "not found" — nothing reaches the real disk). |
| **synchronous** (`swarm_spawn` tool) | PASS (governed) | The model calls `swarm_spawn`; the wired delegate admits the child through `SwarmSession.spawn` + `wait`. Child sources propagate to the parent output; one usage receipt (`rcpt-da-<attempt-id>`) is issued. |
| **asynchronous** (`AsyncSubAgent`) | REFUSED | `DeepAgentsBackend(async_subagents=[...])` raises `SPAWN_CONTROL_UNSUPPORTED` at construction, and no async tool (`start_async_task`, …) is registered on the agent — a model calling one gets `start_async_task is not a valid tool`. Async subagents need a remote Agent Protocol server (LangGraph SDK) or a local ASGI transport behind an async entrypoint; neither exists in the local profile. |
| **nested** (SDK fork) | REFUSED by SDK | A forked subagent (`mode="fork"`) that calls `task` again is refused by the SDK's own `_ForkTaskToolMiddleware` with: "You are a subagent and cannot delegate to another subagent. Complete this task yourself instead of calling this tool again." Observed live in the fork's model input (see `spike.py`, `case_nested_sdk_fork`). An isolated subagent receives no `task` tool at all. |
| **nested** (governed, via `swarm_spawn`) | PASS (governed) | Coordinator → Deep Agents researcher → native leaf → native grandchild: four tasks at depths `[0, 1, 2, 3]`, all admitted through one run ledger and all succeeded. A further nesting past `max_depth` is refused by Swarm admission (covered by `tests/test_deepagents.py::test_nested_delegation_depth_is_enforced_through_deepagents`). |

## What the SDK actually supports (vs. the plan's assumptions)

- **The default subagent can be disabled, but only via a harness
  profile** — there is no `create_deep_agent` argument for it. The
  profile key is derived from the model instance's provider (class
  name for fake models), so the backend derives the key from the
  model it is given; registering under the wrong key silently misses
  (verified: registering under `fakemessageslistchatmodel` while the
  model subclass reported `bindablefakechatmodel` left the `task`
  tool live).
- **There is no supported local async path.** `AsyncSubAgent`
  requires a reachable Agent Protocol server; the "local ASGI
  transport" option needs a running server plus an async entrypoint.
  The backend refuses the path rather than pretending to govern it.
- **Nested SDK delegation is refused by the SDK itself** (fork mode)
  or absent (isolated mode). Governed nesting is therefore the
  backend's `swarm_spawn` tool, which re-enters Swarm admission at
  every level — that is the only nested path this backend admits.
- **The harness runs tools on worker threads.** A `threading.local`
  holding the current task is invisible to the tool; the backend
  uses a `ContextVar` instead (LangChain copies the caller's context
  into the tool invocation — verified live).
- **A fake model must tolerate `bind_tools`.** The stock
  `FakeMessagesListChatModel` / `GenericFakeChatModel` raise
  `NotImplementedError` there; tests and examples use a thin subclass
  returning `self` (canned replies already carry their tool calls).
- **Checkpoint resume works, with one fake-model quirk:** resuming a
  thread replays the canned responses in order, so a resumed run
  that replays a byte-identical tool call already executed in that
  thread is de-duplicated by the harness instead of re-executed.
  Tests use distinct call ids/args per scripted turn.

## Not validated live

- **Real provider models.** All runs use the fake model. With a real
  model, usage comes from `usage_metadata` when reported (the backend
  prefers it); otherwise tokens are estimated as characters // 4, as
  in the native driver. Pricing (`price_minor`) is always 0 — no
  pricing is configured.
- **A remote Agent Protocol server.** The async path was not tested
  against a live server; it is refused, not validated.
- **Cross-process resume.** Execution records are in-memory per
  backend instance; the durable mapping rides on the `TaskAttempt`
  row (`backend_id` / `checkpoint_ref`), which the runtime persists.
  Reconciling across a backend restart from the store alone is not
  implemented.
