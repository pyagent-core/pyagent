"""Every cookbook blueprint in the repo must validate without errors."""

from __future__ import annotations

from pathlib import Path

import pytest
from pyagent_blueprint.loader import load_blueprint
from pyagent_blueprint.validator import BlueprintValidator, IssueSeverity

COOKBOOK = Path(__file__).parents[3] / "examples" / "cookbook"
BLUEPRINTS = sorted(COOKBOOK.glob("**/blueprint.yaml"))


def test_cookbook_blueprints_found() -> None:
    assert BLUEPRINTS


@pytest.mark.parametrize("path", BLUEPRINTS, ids=lambda p: str(p.parent.relative_to(COOKBOOK)))
def test_cookbook_blueprint_validates(path: Path) -> None:
    issues = BlueprintValidator().validate(load_blueprint(path))
    assert [i for i in issues if i.severity == IssueSeverity.ERROR] == []
