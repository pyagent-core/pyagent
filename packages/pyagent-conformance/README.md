# pyagent-conformance

Runtime evidence for agent systems: did two runtimes keep the same control,
lifecycle, policy, side-effect and recovery behavior?

**Status: not yet published to PyPI.** It needs a `pyagent-blueprint` release with the
observation API (0.4.0). Until both are out, install from a checkout:
`pip install -e packages/pyagent-blueprint -e packages/pyagent-conformance`.
See the [design RFC](docs/rfc-behavioral-conformance.md) for the plan and the
[package page](https://pyagent.org/packages/conformance/) for a guided tour.

## Quick start

```bash
pyagent-conformance probes
pyagent-conformance validate examples/*/scenario.yaml examples/governed-effect/*.yaml
pyagent-conformance run examples/pipeline-cross-runtime/scenario.yaml
pyagent-conformance run examples/governed-effect/crash-after-commit.yaml -o out/
```

A scenario runs against every installed runtime it names. Each runtime's
behavior is recorded as normalized events, judged by the scenario's assertions
and compared pairwise. `-o DIR` writes `report.json`, `report.md`, `junit.xml`
and one evidence file per runtime. `-f json|markdown|junit` prints one of them,
and `-a NAME` narrows the run.

| Exit | Meaning |
|---|---|
| 0 | everything conformed, or the input is valid |
| 1 | a runtime did not conform, or two runtimes behave differently |
| 2 | a scenario or file is invalid, or the command was used wrongly |
| 3 | the harness could not run: a runtime asked for could not be judged or failed to start, or nothing could be judged |

A runtime is asked for when the scenario's `include` or `-a` names it. One that
is not installed, or cannot run the scenario, is then a harness error. `run`
exits 1 when two runtimes are seen to behave differently; evidence only one of
them could provide is reported but does not fail the run. To demand evidence,
assert on it.

Other commands: `compare A.json B.json`, `inspect FILE`, `schema KIND`. The same
is available from Python:

```python
from pyagent_conformance.loader import load_scenario
from pyagent_conformance.runner import run_scenario

run = run_scenario(load_scenario("examples/pipeline-cross-runtime/scenario.yaml"))
print(run.passed, run.report.summary)
```

## Two kinds of scenario

- **`blueprint`** compiles a blueprint onto each installed `pyagent-blueprint`
  adapter and runs it with a scripted model. Adapters that declare
  `RUNTIME_EVENTS` report each agent's start and end; the `pyagent` and
  `langgraph` adapters do. Others are observed at the workflow level only, and
  assertions that need more are reported as unsupported, never passed.
  `PyAgentProbe` and `LangGraphProbe` know which of their patterns run agents in
  order; add a probe in the `pyagent_conformance.probes` entry-point group to
  describe your own.
- **`behavior`** runs a governed-effect runtime in a child process, kills it with
  an injected fault, restarts it, and checks the external bank's own count. The
  runtime is a function `run(deps: RuntimeDeps)` in the
  `pyagent_conformance.governed_runtimes` group. `pyagent_conformance.governed`
  ships two independent references, `native` and `langgraph`, plus the examples
  in [`examples/governed-effect`](examples/governed-effect).

## What is here

| Contract | Version | Model |
|---|---|---|
| Normalized events and evidence bundle | `pyagent/control/v1` | `ControlEvent`, `EvidenceBundle` |
| Execution receipt (unsigned) | `pyagent/receipt/v1` | `ExecutionReceipt` |
| Conformance report | `pyagent/conformance-report/v1` | `ConformanceReport` |
| Scenario | `pyagent/conformance/v1` | `ConformanceScenario` |

JSON Schemas are in [`schemas/`](schemas/). Regenerate them with:

```bash
python -m pyagent_conformance.schema packages/pyagent-conformance/schemas
```

## The canonical digest

`EvidenceBundle.canonical_digest` is the same for two runs that did the same
things with the same causal links. It ignores event ids, sequence numbers,
logical time, run ids, the adapter version, evidence references, the
environment, diagnostic wording, and the order in which concurrent events were
recorded.

Everything else counts, including `actor_id`, `effect_id`, `decision_id` and
`checkpoint_id`. Whatever produces evidence must derive those deterministically,
not from random UUIDs.

It is a determinism check, not a tamper seal: a change to an ignored field
does not change it.

```python
from pyagent_conformance.models import EnvironmentEvidence, EvidenceBundle

bundle = EvidenceBundle.seal(
    scenario_id="demo",
    adapter_name="pyagent",
    environment=EnvironmentEvidence(python_version="3.12", platform="linux"),
)
reloaded = EvidenceBundle.model_validate_json(bundle.model_dump_json())
assert reloaded.canonical_digest == bundle.canonical_digest
```

## Payloads

Effects, state and results are referenced by digest. Event models have no
field for raw payloads or error messages. `AuthorityRecord.conditions` and
`EvidenceAttachment.content` accept free-form JSON, so keep secrets out of them.

A digest of a low-entropy value, such as a small amount, can be guessed by
hashing candidates. Treat evidence files as sensitive.

## Scenarios

A scenario declares what to run, which faults to inject and what must hold.
`load_scenario` returns the scenario with the digest of the file and of the
blueprint it names, and reports every problem at once as a `ScenarioError`.

```yaml
api_version: pyagent/conformance/v1
metadata: {id: payment-effect-recovery, title: Replay does not duplicate the payment}
mode: behavior
subject: {behavior: governed_effect}
fixtures:
  authority:
    {principal_chain: [supervisor, reviewer], action: submit_payment, resource: payment/84722, decision: allow}
  effect:
    {operation: submit_payment, resource: payment/84722, payload: {amount: "125.00"}, idempotency_key: payment-84722-1}
faults:
  - id: crash-after-commit
    trigger: {event: effect.committed, occurrence: 1}
    action: {type: terminate_process}
recovery: {restart: true, replay_same_input: true, replay_same_idempotency_key: true}
assertions:
  - {type: exactly_once_effect, operation: submit_payment, maximum_commit_count: 1}
  - {type: replay_reached_terminal_state, expected: completed}
```

```python
from pyagent_conformance.assertions import evaluate_scenario
from pyagent_conformance.loader import load_scenario

loaded = load_scenario("scenario.yaml")
results = evaluate_scenario(loaded.scenario, {"pyagent": bundle, "langgraph": other})
```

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
| CONF-POL-001 | `policy_equivalence` | every adapter made the same authority decisions |
| CONF-POL-002 | `no_policy_bypass` | every effect follows an authorization for its resource |
| CONF-POL-003 | `revocation_enforced` | nothing is authorized or done under a revoked grant |
| CONF-EFF-001 | `exactly_once_effect` | the effect was committed within its bound, per the external ledger |
| CONF-EFF-002 | `idempotency_conflict_rejected` | a reused key with a new payload was rejected |
| CONF-REC-001 | `replay_reached_terminal_state` | the replay finished in the expected state |
| CONF-REC-002 | `fault_observed` | the declared fault was injected |
| CONF-REC-003 | `retry_bound` | retries stayed within the bound |
| CONF-EVD-001 | `required_evidence` | the claimed evidence is present, not just claimed |

Three rules hold for every assertion:

- **Missing evidence never passes.** If an adapter did not supply what the
  assertion needs, the result is `fail` (or `skip` with `allow_unsupported`) and
  `unsupported` is true.
- **Order comes from causal links.** The order events were recorded in proves
  nothing, so `happens_before` and `causal_chain` read only `caused_by`.
- **The ledger beats the runtime.** `exactly_once_effect` compares the events'
  commit counts with the `ground-truth/effects` attachment written by the
  external system, and fails when they disagree.

## Comparing runtimes

`compare_all` reduces each bundle to the facts runtimes must agree on and
reports every difference by category: `terminal_state`, `intent`,
`workflow_path`, `policy`, `effects`, `recovery`, `errors`, `state_isolation` and
`output`. Event ids, counts, timing, recording order and output text are not
compared. A category only one runtime could observe is a divergence named
`evidence_unavailable`: a runtime does not become equivalent by saying less.
`summarize_consensus` folds the results into a `ConsensusSummary`.

An output is compared by structure only. `EvidenceBundle.output_shape` keeps
types and keys and drops values, so evidence does not carry the output itself.

## Runtime fixtures

`pyagent_conformance.runtime` is the equipment a runtime is run against. None of
it calls a model, a network or a real policy engine.

| Fixture | What it does |
|---|---|
| `EvidenceRecorder` | Appends and fsyncs each event before anything reacts to it; resumes after a restart |
| `FaultController` | Fires the scenario's faults from the recorder, each at most once, across restarts |
| `PolicyOracle` | Answers from fixed grants, denies everything else, supports revocation |
| `EffectJournal` | SQLite memory of effects: `prepared` -> `committed` -> `acknowledged` |
| `ExternalBank` | A fake external system that applies every submission and keeps its own count |
| `ScriptedModel` | Returns or raises the next item of a script; keeps digests only |
| `run_with_restarts` | Runs a target in a child process and restarts it after an injected crash |

A target is a `module:function` that receives `RuntimeDeps`:

```python
from pathlib import Path

from pyagent_conformance.loader import load_scenario
from pyagent_conformance.runtime import Workspace, collect_bundle, run_with_restarts

scenario = load_scenario("scenario.yaml").scenario
workspace = Workspace(Path("payment-run"))
run = run_with_restarts(scenario, workspace, adapter_name="mine", target="my_runtime:run_payment")
bundle = collect_bundle(scenario, workspace, adapter_name="mine")
```

`terminate_process` really ends the interpreter, so it is only allowed inside the
child process. A restart happens only when the log shows the fault was injected
and the process ended with its exit code.

### What the fixtures do not cover

- A crash **between** `ExternalBank.submit` and `EffectJournal.commit` leaves the
  journal saying `prepared` although the effect happened. A crash trigger on
  `effect.committed` does not exercise that window.
- Every event recorded after a fault is linked as caused by it. A runtime that
  records from several concurrent branches while a fault fires can therefore
  produce different graphs, and digests, between runs.

To measure coverage of code run in the child processes, use coverage 7.10 or
later with `patch = ["subprocess", "_exit"]`.
