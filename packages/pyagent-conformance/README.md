# pyagent-conformance

Runtime evidence for agent systems: did two runtimes keep the same control,
lifecycle, policy, side-effect and recovery behavior?

**Status: foundation only, not yet published to PyPI.** This release holds the
data contracts. It does not run scenarios, observe adapters, evaluate
assertions or provide a CLI. See the [design RFC](docs/rfc-behavioral-conformance.md)
for the plan.

## What is here

| Contract | Version | Model |
|---|---|---|
| Normalized events and evidence bundle | `pyagent/control/v1` | `ControlEvent`, `EvidenceBundle` |
| Execution receipt (unsigned) | `pyagent/receipt/v1` | `ExecutionReceipt` |
| Conformance report | `pyagent/conformance-report/v1` | `ConformanceReport` |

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
