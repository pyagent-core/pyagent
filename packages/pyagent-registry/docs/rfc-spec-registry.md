# RFC: a registry of Blueprint specs across teams

Status: proposed. Design only; nothing described here is implemented.

## Problem

A Blueprint file describes one agent system. Nothing records which specs exist,
who owns them, which one is in use, or which specs rely on each other. A team
that changes a spec has no way to find out who to tell.

## Scope

A registry kept in Git (or a plain directory): one index file that lists specs,
a CLI to query and check it, and no service.

Not in scope: approval records, phase gating, evidence collection, impact
reports, remote or cross-repository references, and any change to the frozen
`pyagent/v1` schema. Impact reports and promotion are sketched under
[Later work](#later-work) only to show that the index can support them.

## Current behavior this builds on

| Behavior in `pyagent-blueprint` | Consequence here |
|---|---|
| `MetadataSpec` has `name`, `version` (default `0.1.0`), `description`, `tags`, `owner` (default `""`). `name` and `version` are unconstrained strings. | Identity can be read from the spec. A missing version looks like `0.1.0`, and `owner` is often empty. |
| `BlueprintSpec` ignores unknown top-level keys, and so do most nested models (`WorkflowSpec` forbids them). | A `status` or `depends_on` written into a spec is dropped without a message. |
| `api_version` is a plain string; `load_blueprint` accepts any value. | The registry must check it. |
| Every reference the schema defines (agents, providers, contracts, tools, guardrails) is a name local to the file or resolved at run time. | One spec cannot reference another, so a dependency can only be declared, never verified. |

Of the 35 `blueprint.yaml` files under `examples/cookbook/`, all set
`version`, 2 set `owner` and none declare `contracts`.

## Design

### Index file

`pyagent-registry.yaml`, at the root of the tree that holds the specs:

```yaml
api_version: pyagent/registry/v1
specs:
  - path: onboarding/blueprint.yaml
    status: current
  - path: support-router/blueprint.yaml
    status: draft
    depends_on: [customer-onboarding]
```

| Field | Meaning |
|---|---|
| `path` | Spec file, relative to the index. It must resolve, symlinks included, to a file under the index's directory. |
| `status` | `draft`, `current` or `deprecated`. |
| `depends_on` | Optional list of spec names (`metadata.name`). |

`name`, `version`, `owner`, `description` and `tags` are **not** in the index.
Every command reads them from the spec with `load_blueprint`, so the two cannot
disagree. The cost is parsing every spec per command, which is acceptable for
hundreds of files.

The index is loaded strictly: unknown fields, duplicate keys and YAML aliases
are errors. A mistyped `depend_on` must not disappear the way an unknown
Blueprint key does.

Identity rules:

- An entry is identified by its `path`.
- `(name, version)` is unique across the registry.
- At most one entry per `name` is `current`. A new version can sit beside it as
  a `draft` in a second file.

`status` is a claim made by whoever merged the change. In this version the
review of that pull request is the only control on it.

### Dependencies

`A depends_on B` means "a change to B may affect A". The edge is declared by
A's authors in the index; the registry does not read prompts, tools or
workflows to confirm it, and cannot tell that an edge is missing.

Edges name specs rather than paths, so moving a file does not break them.
Renaming a spec does, and `check` reports the dangling edge. Each entry carries
its own `depends_on`, because two versions of a spec may depend on different
things.

### Checks

`check` is the command to run in CI. It exits 1 on any error.

| Condition | Severity |
|---|---|
| Index cannot be parsed, has unknown fields or an unknown `api_version` | error |
| A path is missing, leaves the root or is listed twice | error |
| A spec fails `load_blueprint`, or its `api_version` is not `pyagent/v1` | error |
| Repeated `(name, version)`, or two `current` entries for one name | error |
| `depends_on` names an unregistered spec or the spec itself, or forms a cycle | error |
| A `current` entry has an empty `owner`, or `version` is not written in the file | error |
| A `draft` entry has an empty `owner` | warning |
| A `current` entry depends on a name that has no `current` entry | warning |
| A spec has a top-level `status` or `depends_on` key, which the loader ignores | warning |

"Written in the file" is read from Pydantic's `model_fields_set` on the loaded
metadata. Cycles are errors because relaxing that rule later is easy and
introducing it later is not.

`check` does not run `BlueprintValidator` or contract tests. Those depend on
which adapters are installed, and belong to [promotion](#promotion-to-current).

### CLI

A separate `pyagent-registry` command. Every subcommand takes
`--index PATH` (default `./pyagent-registry.yaml`).

```bash
pyagent-registry init
pyagent-registry add support-router/blueprint.yaml --depends-on customer-onboarding
pyagent-registry list --status current --owner platform-team
pyagent-registry dependencies support-router --transitive
pyagent-registry dependencies customer-onboarding --reverse
pyagent-registry check
```

- `add` defaults to `--status draft`. It refuses an entry that would make
  `check` report an error, so a dependency is added before its dependents. It
  rewrites the index with entries sorted by path; comments in the file are not
  preserved.
- `list` also filters by `--tag`, and `list` and `dependencies` accept
  `--json`. An entry whose spec does not load is shown with the error, not
  omitted.
- `dependencies` takes a spec name. `--reverse` lists the specs that depend on
  it; `--transitive` follows the edges.
- Changing status or removing an entry is a hand edit to the index, reviewed
  like any other change.

### Where it lives

A new package, `pyagent-registry`, depending only on `pyagent-blueprint` and
using its public `load_blueprint` and `BlueprintLoadError`.

`pyagent-blueprint` is about one spec at a time. Promotion will later need
conformance results, and a separate package can depend on both
`pyagent-blueprint` and `pyagent-conformance` without making Blueprint depend
on either the registry or conformance. The price is release wiring: a workspace
member, CI install steps and a publish job.

### Alternatives rejected

| Alternative | Why not |
|---|---|
| `status` and `depends_on` in the spec | The schema is frozen, and the loader drops unknown keys. |
| `x-pyagent:` keys or `metadata.tags` in the spec | Extension keys at the top level or in `metadata` are dropped by the loaded model; tags would be an untyped encoding inside strings. |
| One sidecar file per spec | Discovery needs a naming convention and a tree walk, and no single diff shows a change to the graph. |
| A module in `pyagent-blueprint` | See above. |
| A service | Git already provides history, review and access control. |

## Later work

Neither of these is built by this proposal.

### Impact report

Given a spec name, walk the reverse edges and list each affected spec with its
owner, status and the chain that reaches it. Given an older Git revision as
well, attach `BlueprintDiffer` output for the changed spec.

Two limits to carry into that design:

- The report can only say "declared dependents". It cannot claim to be complete.
- The differ's severity must not decide who is listed. It is chosen from the
  last key of the changed path and the kind of change, so removing a workflow is a `warning` and changing a
  contract's output `type` is `info`. Neither is `breaking`.

### Promotion to current

Promotion would move a `draft` to `current` only with evidence bound to the
SHA-256 of the spec file's bytes, stored outside the index. Editing the spec
changes the hash and makes the evidence stale. Each kind of evidence needs more
than its command's exit code today:

| Evidence | What a gate has to add |
|---|---|
| `validate` passes | Warnings exit 0. The pattern-name check is skipped when no installed adapter declares patterns, and agent refs inside lists (such as pipeline `stages`) are not checked. Record the installed adapters and versions. |
| Contract tests pass | A spec with no `contracts` prints `0/0 passed` and exits 0, so require at least one result and report workflows without a contract. The run uses `MockLLM` and needs the `pyagent` extra. It checks that output is non-empty, is a string where one is declared, and that the test input fits `max_tokens`. It checks no quality or SLA values: a smoke test. |
| Conformance receipt | `ExecutionReceipt` is a model that nothing produces yet. It is unsigned, holds no pass/fail verdict, and none of its digests is defined as covering the Blueprint file, so the gate would also need the conformance report and its scenario. |

Unsigned evidence committed to the repository can be written by anyone who can
merge, so CI should regenerate it rather than trust a committed copy. Approval
records and phase gating would come after this.

## Open questions

1. **Separate team repositories.** Specs must sit under the index's directory.
   Are submodules or copied files acceptable, or are remote references needed?
2. **Name collisions.** Names are unique registry-wide. Should they be
   namespaced? Namespacing by `owner` would break edges at every reorganisation.
3. **Edits to a current spec.** A file edited in place stays `current`, with or
   without a version bump. Should `check --against <git-ref>` require a bump
   before evidence-based promotion exists?
4. **Version pinning.** Should an edge record the version it was written
   against? Version strings are not validated as semantic versions today.
5. **One index or several.** A single file is a shared merge point and cannot be
   split by `CODEOWNERS`. Do large organisations need per-team includes?
6. **Non-spec dependencies.** Should edges cover shared tools, guardrails or
   providers, which specs also name but the registry does not track?
7. **Conformance inputs.** Will `ConformanceReport.scenario.digest` include the
   Blueprint digest, as `LoadedScenario.digest()` does? Promotion needs that
   binding.
8. **Package name.** `pyagent-registry` could be confused with the adapter,
   pattern, provider and swarm registries. Its availability on PyPI has not
   been checked; `pyagent-specs` is an alternative.
