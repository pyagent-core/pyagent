"""Reference runtimes for the governed-effect behavior scenarios.

A governed-effect runtime is a function ``run(deps)``, or a coroutine function,
that takes ``pyagent_conformance.runtime.RuntimeDeps`` and does one thing: submit
the scenario's effect to an external system, under the scenario's authority, so
that it happens at most once however often the process dies. It reports what it
does only through ``deps.recorder``, and it uses the fixtures it is given:

- ``deps.oracle`` makes every authorization decision;
- ``deps.journal`` is its durable idempotency record;
- ``deps.bank`` is the external system, which is not idempotent.

A runtime registers by naming ``module:function`` in the
``pyagent_conformance.governed_runtimes`` entry-point group. The function runs in
a child process of its own, and may be killed there by an injected fault.

The two runtimes here are references for the protocol, not the production
swarm runtime. ``native`` is plain Python and ``langgraph`` is a LangGraph
``StateGraph``. They share no orchestration code on purpose: two
implementations written independently are what a comparison needs.
"""

GOVERNED_GROUP = "pyagent_conformance.governed_runtimes"

__all__ = ["GOVERNED_GROUP"]
