"""``pyagent/receipt/v1``: digests of one run, unsigned for now but signable."""

from __future__ import annotations

from typing import Literal

from pyagent_conformance.models.base import (
    RECEIPT_API_VERSION,
    Digest,
    Identifier,
    StrictModel,
)


class ExecutionReceipt(StrictModel):
    api_version: Literal["pyagent/receipt/v1"] = RECEIPT_API_VERSION
    scenario_id: Identifier
    run_id: Identifier
    adapter_name: Identifier
    intent_digest: Digest
    evidence_bundle_digest: Digest
    result_digest: Digest | None = None
    assertion_summary_digest: Digest
    signature_algorithm: str | None = None
    signer: str | None = None
    signature: str | None = None
