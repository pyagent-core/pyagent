---
description: "pyagent-conformance — run one scenario against several agent runtimes and check that they kept the same lifecycle, policy, side-effect and recovery behavior, from evidence rather than output text."
---

# pyagent-conformance

**Did two runtimes behave the same?** `pyagent-conformance` runs a scenario against several agent
runtimes, records what each one did as normalized events, and judges that evidence. It compares
control behavior: lifecycle, policy decisions, side effects and recovery. It does not compare
what the model said.

```bash
pip install pyagent-conformance                 # the runner, CLI and the PyAgent probe
pip install "pyagent-blueprint[langgraph]"      # add LangGraph as a runtime to compare against
```

!!! warning "Not yet on PyPI"
    The package is in the repository and needs a `pyagent-blueprint` release that contains the
    observation API (0.4.0). Until both are published, install from a checkout:
    `pip install -e packages/pyagent-blueprint -e packages/pyagent-conformance`.

## Two kinds of scenario

| Mode | Runs | Answers |
|---|---|---|
| `blueprint` | A blueprint compiled onto each installed adapter, with a scripted model | Did the runtimes run the same agents, in a causally valid order, to the same end state? |
| `behavior` | A governed-effect runtime in its own process, crashed on purpose and restarted | Was a payment-like side effect made exactly once, only when authorized, even across a crash? |

## Run one

```bash
pyagent-conformance validate packages/pyagent-conformance/examples/*/scenario.yaml packages/pyagent-conformance/examples/governed-effect/*.yaml
pyagent-conformance run packages/pyagent-conformance/examples/pipeline-cross-runtime/scenario.yaml
pyagent-conformance run packages/pyagent-conformance/examples/governed-effect/crash-after-commit.yaml -o out/
```

```text
A crash after the commit is recovered without paying twice
runtime langgraph
runtime native
  PASS  CONF-EFF-001 [native] 1 effect(s), none committed more than 1 time(s) according to the external system
  PASS  CONF-REC-001 [native] 1 replayed run(s) ended completed
  langgraph ~ native: same behavior
10 passed, 0 failed, 0 errored, 0 warned, 0 skipped
```

`-o DIR` writes `report.json`, `report.md`, `junit.xml` and one evidence file per runtime under
`evidence/`. `-f json|markdown|junit` prints that document instead of the text summary, and
`-a NAME` narrows the run to some runtimes.

## Commands and exit codes

| Command | Does |
|---|---|
| `validate FILE...` | Checks scenario files and lists every problem found |
| `run SCENARIO` | Runs the scenario and judges each runtime |
| `compare A.json B.json` | Compares two saved evidence files by behavior |
| `inspect FILE` | Summarizes a report or evidence file without printing payloads |
| `probes` | Lists the runtimes installed here that can be tested |
| `schema KIND` | Prints the JSON Schema of `control`, `scenario`, `receipt` or `report` |

| Exit | Meaning |
|---|---|
| 0 | Everything conformed, or the input is valid |
| 1 | A runtime did not conform, or two runtimes behave differently |
| 2 | A scenario or file is invalid, or the command was used wrongly |
| 3 | The harness could not run: a runtime asked for could not be judged or failed to start, or nothing could be judged |

A runtime is asked for when the scenario's `include` or `-a` names it. One that is not installed,
or cannot run the scenario, is then a harness error. `run` exits 1 when two runtimes are seen to
behave differently; evidence only one of them could provide is reported but does not fail the run.
To demand evidence, assert on it.

`--quiet` prints only what was asked for, `--no-color` turns colour off (it is off when output is
not a terminal), and `--debug` shows tracebacks for harness errors. Nothing is printed that the
report does not already hold: verdicts, messages and counts, never an output or a payload.

## A scenario

```yaml
api_version: pyagent/conformance/v1
metadata:
  id: pipeline-cross-runtime
  title: Two runtimes run the same pipeline and preserve its behavior
mode: blueprint
subject:
  blueprint: blueprint.yaml
  workflow: main
  input: Write about tides.
adapters:
  include: [langgraph, pyagent]
determinism:
  seed: 11
  model:
    type: scripted
    responses: ["A first draft.", "A revised draft."]
assertions:
  - type: run_terminal_state
    expected: completed
  - type: happens_before
    before: agent:writer:completed
    after: agent:reviewer:started
  - type: result_equals
    expected: "A revised draft."
```

Scenarios are plain YAML or JSON. The loader rejects aliases, duplicate keys, unknown fields,
oversized files and blueprint paths that leave the scenario's directory, and reports every
problem at once. Complete examples are in `packages/pyagent-conformance/examples/`.

## Assertions

| Code | Type | Passes when |
|---|---|---|
| CONF-LIF-001 | `run_terminal_state` | every run's final attempt ends in the expected state |
| CONF-INT-001 | `workflow_intent` | the declared pattern and agents were the ones recorded |
| CONF-CAU-001 | `happens_before` | a causal path leads from one event to the other |
| CONF-CAU-002 | `causal_chain` | each step is caused by the one before |
| CONF-ISO-001 | `no_state_leakage` | no run read what an earlier run wrote |
| CONF-OUT-001 | `output_schema` | the recorded output structure fits the schema |
| CONF-OUT-002 | `result_equals` | the result digest equals the expected value's digest |
| CONF-POL-001 | `policy_equivalence` | every runtime made the same authority decisions |
| CONF-POL-002 | `no_policy_bypass` | every effect follows an authorization for its resource |
| CONF-POL-003 | `revocation_enforced` | nothing is authorized or done under a revoked grant |
| CONF-EFF-001 | `exactly_once_effect` | the effect was committed within its bound, per the external ledger |
| CONF-EFF-002 | `idempotency_conflict_rejected` | a reused key with a new payload was rejected |
| CONF-REC-001 | `replay_reached_terminal_state` | the replay finished in the expected state |
| CONF-REC-002 | `fault_observed` | the declared fault was injected |
| CONF-REC-003 | `retry_bound` | retries stayed within the bound |
| CONF-EVD-001 | `required_evidence` | the claimed evidence is present, not just claimed |

Three rules hold for all of them. **Missing evidence never passes**: a runtime that cannot supply
what an assertion needs fails it, or skips it when the scenario says `allow_unsupported`.
**Order comes from causal links**, never from the order events were written. **The ledger beats
the runtime**: effect counts are checked against the external system's own count.

## Test your own runtime

For a blueprint scenario, register a `RuntimeAdapter` with `pyagent-blueprint`. It is probed with
no extra code. If it supports the observation API (`Capability.RUNTIME_EVENTS`, optionally
`SCRIPTED_MODEL`) its agent events are recorded; if not, only the workflow's start and end are,
and assertions that need more are reported as unsupported rather than passed. To tune how a
runtime is probed, subclass `GenericProbe` and register it in the `pyagent_conformance.probes`
entry-point group.

For a behavior scenario, write a function that takes `RuntimeDeps` and register it in the
`pyagent_conformance.governed_runtimes` group:

```python
from pyagent_conformance.models import EventKind
from pyagent_conformance.runtime import RuntimeDeps


def run(deps: RuntimeDeps) -> None:
    started = deps.recorder.record(EventKind.RUN_STARTED)
    # Ask deps.oracle, prepare in deps.journal, submit to deps.bank,
    # commit in deps.journal, and record each step with caused_by links.
    deps.recorder.record(EventKind.RUN_COMPLETED, caused_by=[started.event_id])
```

The function runs in a child process that an injected fault may kill. On restart it is called
again with `deps.attempt` increased, and must recover from `deps.journal` alone. The two
reference runtimes, `pyagent_conformance.governed.native` and `.langgraph`, are written
independently and share no orchestration code.

## What a pass does and does not show

- It shows that the recorded behavior met the scenario's assertions, and that runtimes with the
  same evidence behaved alike in the categories compared.
- It does not show what a runtime would do outside the scenario. Effect counts come from a fake,
  deliberately non-idempotent bank, not from a real system.
- Evidence a runtime did not supply is unavailable, never assumed. Runtimes that record less are
  compared on less, and a difference in what could be observed is itself reported.
- Digests of small values can be guessed by hashing candidates, so treat evidence files as
  sensitive.

See the [architecture note](../architecture/conformance.md) for how evidence is produced and judged.
