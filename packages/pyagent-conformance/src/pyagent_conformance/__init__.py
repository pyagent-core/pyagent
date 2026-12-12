"""PyAgent Conformance: runtime evidence for agent systems.

This release holds the data contracts: normalized events, evidence bundles,
receipts, reports and their deterministic digests. Probes, assertions and a
CLI are not part of it yet.
"""

from pyagent_conformance.hashing import canonical_json, digest
from pyagent_conformance.models import (
    CONTROL_API_VERSION,
    RECEIPT_API_VERSION,
    REPORT_API_VERSION,
    AssertionResult,
    ConformanceReport,
    ControlEvent,
    EventKind,
    EvidenceBundle,
    ExecutionReceipt,
)

__version__ = "0.1.0"

__all__ = [
    "CONTROL_API_VERSION",
    "RECEIPT_API_VERSION",
    "REPORT_API_VERSION",
    "AssertionResult",
    "ConformanceReport",
    "ControlEvent",
    "EventKind",
    "EvidenceBundle",
    "ExecutionReceipt",
    "__version__",
    "canonical_json",
    "digest",
]
