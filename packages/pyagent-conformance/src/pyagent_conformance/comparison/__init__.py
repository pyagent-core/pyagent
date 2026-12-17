"""Comparing runtimes by behavior, not by output text or event order."""

from pyagent_conformance.comparison.comparator import (
    UNAVAILABLE,
    behavior_differs,
    compare_all,
    compare_pair,
)
from pyagent_conformance.comparison.consensus import summarize_consensus
from pyagent_conformance.comparison.event_graph import EventGraph, StateLeak, find_state_leaks
from pyagent_conformance.comparison.normalizer import CATEGORY_EVIDENCE, Fact, facts

__all__ = [
    "CATEGORY_EVIDENCE",
    "UNAVAILABLE",
    "EventGraph",
    "Fact",
    "StateLeak",
    "behavior_differs",
    "compare_all",
    "compare_pair",
    "facts",
    "find_state_leaks",
    "summarize_consensus",
]
