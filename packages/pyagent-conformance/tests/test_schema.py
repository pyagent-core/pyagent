from __future__ import annotations

from pathlib import Path

import pytest

from pyagent_conformance.models import EventKind
from pyagent_conformance.schema import SCHEMAS, generate_schema, main, stale_schemas

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


def test_committed_schemas_match_the_models() -> None:
    assert stale_schemas(SCHEMA_DIR) == [], (
        "run: python -m pyagent_conformance.schema packages/pyagent-conformance/schemas"
    )


def test_control_schema_maps_every_event_kind() -> None:
    items = generate_schema("control")["properties"]["events"]["items"]
    assert set(items["discriminator"]["mapping"]) == {kind.value for kind in EventKind}


def test_write_then_check(tmp_path: Path) -> None:
    assert main([str(tmp_path)]) == 0
    assert main(["--check", str(tmp_path)]) == 0
    (tmp_path / SCHEMAS["receipt"][0]).write_text("{}")
    assert main(["--check", str(tmp_path)]) == 1


def test_bad_invocations() -> None:
    assert main([]) == 2
    with pytest.raises(ValueError, match="unknown schema kind"):
        generate_schema("nonsense")


def test_scenario_schema_lists_every_assertion_type() -> None:
    from pyagent_conformance.assertions import assertion_codes

    schema = generate_schema("scenario")
    names = {
        branch["properties"]["type"]["const"]
        for branch in schema["$defs"].values()
        if "type" in branch.get("properties", {}) and "const" in branch["properties"]["type"]
    }
    assert set(assertion_codes()) <= names


def test_scenario_schema_accepts_the_output_schema_alias() -> None:
    schema = generate_schema("scenario")
    definition = next(d for name, d in schema["$defs"].items() if name.endswith("OutputSchema"))
    assert "schema" in definition["properties"]
