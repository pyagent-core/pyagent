"""JSON Schemas generated from the models.

``python -m pyagent_conformance.schema DIR`` writes them;
``--check`` fails if the files in ``DIR`` are out of date.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pyagent_conformance.models import ConformanceReport, EvidenceBundle, ExecutionReceipt
from pyagent_conformance.models.scenario import ConformanceScenario

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import BaseModel

SCHEMAS: dict[str, tuple[str, type[BaseModel]]] = {
    "control": ("pyagent-control-v1.schema.json", EvidenceBundle),
    "scenario": ("pyagent-conformance-v1.schema.json", ConformanceScenario),
    "receipt": ("pyagent-receipt-v1.schema.json", ExecutionReceipt),
    "report": ("pyagent-conformance-report-v1.schema.json", ConformanceReport),
}


def generate_schema(kind: str) -> dict[str, Any]:
    """The JSON Schema for ``control``, ``receipt`` or ``report``."""
    if kind not in SCHEMAS:
        raise ValueError(f"unknown schema kind {kind!r}; choose from {sorted(SCHEMAS)}")
    _, model = SCHEMAS[kind]
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **model.model_json_schema()}


def render_schema(kind: str) -> str:
    return json.dumps(generate_schema(kind), indent=2, sort_keys=True) + "\n"


def stale_schemas(directory: Path) -> list[str]:
    """File names in ``directory`` that are missing or differ from the models."""
    stale = []
    for kind, (name, _) in SCHEMAS.items():
        path = directory / name
        if not path.is_file() or path.read_text(encoding="utf-8") != render_schema(kind):
            stale.append(name)
    return stale


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    check = "--check" in args
    paths = [arg for arg in args if arg != "--check"]
    if len(paths) != 1:
        print("usage: python -m pyagent_conformance.schema [--check] DIR", file=sys.stderr)
        return 2
    directory = Path(paths[0])
    if check:
        stale = stale_schemas(directory)
        for name in stale:
            print(f"out of date: {name}", file=sys.stderr)
        return 1 if stale else 0
    directory.mkdir(parents=True, exist_ok=True)
    for kind, (name, _) in SCHEMAS.items():
        (directory / name).write_text(render_schema(kind), encoding="utf-8")
        print(f"wrote {directory / name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
