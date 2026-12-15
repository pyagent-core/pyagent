# Changelog

All notable changes to the PyAgent packages are documented here.

### Released versions
## [0.1.0] – 2026-11-23 (pyagent-dns initial release)
## [0.3.1] – 2026-08-08 (pyagent-blueprint only)
## [0.3.0] – 2026-08-08
## [0.2.4] – 2026-06-19
## [0.2.0] – 2026-06-08
## [0.1.0] – 2026-06-07

## [Unreleased]

### Added
- `pyagent-conformance` (not yet published): behavioral conformance between agent runtimes. Runs a
  scenario against every installed runtime, records normalized control events, judges sixteen
  `CONF-*` assertions and compares runtimes pairwise. Includes probes for the PyAgent and LangGraph
  adapters, governed-effect runtimes that are crashed and restarted for real, JSON/Markdown/JUnit
  reports and a `pyagent-conformance` command (`validate`, `run`, `compare`, `inspect`, `probes`,
  `schema`; exit codes 0, 1, 2, 3). Docs: `docs/packages/conformance.md`.
- `pyagent-blueprint` 0.4.0: an observation boundary on `RuntimeAdapter` — `Capability.RUNTIME_EVENTS`
  and `Capability.SCRIPTED_MODEL`, `AdapterEvent`/`AdapterEventSink`, `AdapterExecutionContext` and
  `ScriptedResponses` — plus matching conformance-suite tests. The PyAgent and LangGraph adapters
  now emit workflow and agent events and answer from a script when one is supplied.

### Changed
- `pyagent-blueprint` `RuntimeGraph` accepts `workflow_agents`, the agents each workflow runs.

## [0.1.0] – 2026-11-23 (pyagent-dns)

### Added
- Initial release of `pyagent-dns`: cryptographic naming and capability authorization for multi-agent systems.
- Naming Plane: Ed25519 canonical JSON record signing and verification (`signing.py`), tamper-evident `NameRecord` specifications (`records.py`), semver-aware `NameRegistry` (`registry.py`), and TTL-cached `Resolver` (`resolver.py`).
- Authority Plane: Directional `AuthorityGraph` (`authority.py`) with strict 8-step authorization check order and monotonic downward attenuation across 8 dimensions.
- `DnsMiddleware` (`middleware.py`) providing zero-overhead interception of ReAct tool calls (`guard_tools`) and supervisor agent handoffs (`wrap_agent`, `wrap_all`).
- Optional extensions: `x-pyagent:dns` blueprint extension (`blueprint.py`), resolution and decision trace events (`events.py`), and compiler diagnostics (`diagnostics.py`).
- Security cookbook recipe: `examples/cookbook/security/tool_authorization/` demonstrating declarative blueprint loading, FastAPI authorization endpoint, and guarded ReAct execution.
- Architecture Decision Record: `Naming Is Not Authorization` (`architecture/decisions/naming-is-not-authorization.md`).

## [0.3.1] – 2026-08-08 (pyagent-blueprint only)

### Added
- `pyagent-blueprint`: four new optional adapters, each certified against the `RuntimeAdapter`
  conformance suite and installable as an extra rather than a separate package:
  - `pip install "pyagent-blueprint[langgraph]"` — targets LangGraph `StateGraph`
  - `pip install "pyagent-blueprint[crewai]"` — targets CrewAI `Crew`
  - `pip install "pyagent-blueprint[openai-agents]"` — targets the OpenAI Agents SDK
  - `pip install "pyagent-blueprint[semantic-kernel]"` — targets Microsoft Semantic Kernel

  These shipped briefly as four separate PyPI packages
  (`pyagent-blueprint-adapter-{langgraph,crewai,openai-agents,semantic-kernel}`) before this
  release; that never fully succeeded (PyPI requires a manually-configured Trusted Publisher per
  new project name) and was reverted in favor of extras, which give the same install-time
  dependency isolation without the added packaging overhead.

## [0.3.0] – 2026-08-08

### Added
- `pyagent-blueprint` — pluggable `RuntimeAdapter` framework: a blueprint now compiles onto any
  conforming adapter, not just the native `pyagent` pattern registry. Ships with a zero-dependency
  reference implementation (`single_agent`, `sequential_chain`, `state_machine`, `simple_loop`)
  usable with no extra installs.

### Changed
- `pyagent-blueprint`: the `pyagent-patterns`/`pyagent-router`/`pyagent-providers`/`pyagent-context`
  dependency chain moved from required to an optional `pyagent` extra
  (`pip install "pyagent-blueprint[pyagent]"`) — installing `pyagent-blueprint` alone now only pulls
  in the zero-dependency reference adapters.
- `pyagent-blueprint` CLI: `simulate` renamed to `test` (`pyagent-blueprint test blueprint.yaml`) to
  reflect that it runs contract-conformance checks against a `MockLLM`, not a live simulation.
- Fixed blueprint compiler bugs surfaced while re-wiring all 34 example blueprints against the new
  adapter framework.

## [0.2.4] – 2026-06-19

### Added
- `pyagent-studio` — `kubectl`-style CLI + FastAPI web dashboard (simulate, diff, trace explorer,
  governance).
- `robots.txt`, Open Graph/Twitter cards, JSON-LD, and SEO-focused homepage copy.

## [0.2.0] – 2026-06-08
## [0.1.0] – 2026-06-07

### Added
- `pyagent-patterns` – 18 composable multi-agent orchestration patterns (supervisor, pipeline, fan-out/fan-in, hierarchical, orchestrator-workers, self-reflection, cross-reflection, debate, voting, evaluator-optimizer, role-based, layered, topology, blackboard, talker-reasoner, swarm, human-in-the-loop, ReAct)
- `pyagent-compress` – inter-agent message compression and token budget management
- `pyagent-router` – difficulty-aware routing and model selection
- `pyagent-trace` – pattern-aware OpenTelemetry tracing
- `pyagent-all` – meta-package installing all of the above
