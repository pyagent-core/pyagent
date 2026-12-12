"""Shared base model and schema version identifiers."""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, StringConstraints

CONTROL_API_VERSION: Final = "pyagent/control/v1"
RECEIPT_API_VERSION: Final = "pyagent/receipt/v1"
REPORT_API_VERSION: Final = "pyagent/conformance-report/v1"
SCENARIO_API_VERSION: Final = "pyagent/conformance/v1"

Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(min_length=1)]


class StrictModel(BaseModel):
    """Immutable and closed: an unknown field is an error, never silently dropped."""

    model_config = ConfigDict(frozen=True, extra="forbid")
