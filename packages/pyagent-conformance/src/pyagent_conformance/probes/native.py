"""Probes for the runtimes PyAgent ships adapters for.

They add one thing to ``GenericProbe``: what the runtime's own design says about
order. A pipeline runs its stages one after another, so a stage that started
later is recorded as caused by the one before it. Parallel patterns keep the
structural links only.
"""

from __future__ import annotations

from pyagent_conformance.probes.generic import GenericProbe

SEQUENTIAL_PATTERNS = frozenset({"single", "pipeline"})


class PyAgentProbe(GenericProbe):
    """Observes the native PyAgent runtime (``pyagent-patterns``)."""

    def runs_agents_in_order(self, pattern: str) -> bool:
        return pattern in SEQUENTIAL_PATTERNS


class LangGraphProbe(GenericProbe):
    """Observes LangGraph through the blueprint adapter.

    The adapter compiles every workflow to one linear chain of nodes, so agents
    always run in the order listed. This probe never imports LangGraph.
    """

    def runs_agents_in_order(self, pattern: str) -> bool:
        return True
