"""Load and validate a scenario file.

Scenario files may come from third parties, so loading is strict: no YAML
anchors or aliases (they can expand without bound), no duplicate keys (YAML
would silently keep the last), a size cap, and a blueprint path that cannot
leave the scenario's own directory.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import yaml
from pydantic import ValidationError

from pyagent_conformance.hashing import digest
from pyagent_conformance.models.scenario import BlueprintSubject, ConformanceScenario

MAX_SCENARIO_BYTES = 1024 * 1024
MAX_BLUEPRINT_BYTES = 8 * 1024 * 1024


class ScenarioProblem(NamedTuple):
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.message}" if self.path else self.message


class ScenarioError(ValueError):
    """The scenario cannot be used. ``problems`` lists every reason found."""

    def __init__(self, source: str, problems: list[ScenarioProblem]) -> None:
        self.source = source
        self.problems = problems
        super().__init__(f"{source}: " + "; ".join(str(p) for p in problems))


@dataclass(frozen=True)
class LoadedScenario:
    scenario: ConformanceScenario
    source: Path | None = None
    blueprint_path: Path | None = None
    blueprint_digest: str | None = None
    """sha256 of the blueprint file's bytes."""

    def digest(self) -> str:
        """Identifies the scenario and the exact blueprint it runs."""
        return digest({"scenario": self.scenario.digest(), "blueprint": self.blueprint_digest})


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses aliases and duplicate keys."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()  # type: ignore[no-untyped-call]
            raise yaml.constructor.ConstructorError(
                None, None, "YAML aliases are not allowed in scenarios", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


def _parse(text: str, name: str, *, as_json: bool) -> Any:
    try:
        if as_json:
            return json.loads(text, object_pairs_hook=_reject_duplicates)
        return yaml.load(text, Loader=_StrictLoader)
    except (yaml.YAMLError, ValueError) as exc:
        message = str(exc).replace("\n", " ")
        raise ScenarioError(
            name, [ScenarioProblem("", f"not valid {'JSON' if as_json else 'YAML'}: {message}")]
        ) from None


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate key {next(k for k in keys if keys.count(k) > 1)!r}")
    return dict(pairs)


def _problems_from(error: ValidationError) -> list[ScenarioProblem]:
    problems: dict[ScenarioProblem, None] = {}
    for item in error.errors(include_url=False):
        path = ".".join(str(part) for part in item["loc"])
        message = item["msg"].removeprefix("Value error, ")
        problems[ScenarioProblem(path, message)] = None
    return list(problems)


def load_scenario_text(
    text: str, *, base_dir: Path | None = None, name: str = "<scenario>", as_json: bool = False
) -> LoadedScenario:
    """Validate scenario text.

    Without ``base_dir`` a blueprint reference cannot be resolved, so the
    blueprint file is neither checked nor digested.

    Raises:
        ScenarioError: With every problem found.
    """
    if len(text.encode("utf-8")) > MAX_SCENARIO_BYTES:
        raise ScenarioError(name, [ScenarioProblem("", f"larger than {MAX_SCENARIO_BYTES} bytes")])
    data = _parse(text, name, as_json=as_json)
    if not isinstance(data, dict):
        raise ScenarioError(name, [ScenarioProblem("", "the document must be a mapping")])
    try:
        scenario = ConformanceScenario.model_validate(data)
    except ValidationError as exc:
        raise ScenarioError(name, _problems_from(exc)) from None

    blueprint_path: Path | None = None
    blueprint_digest: str | None = None
    if isinstance(scenario.subject, BlueprintSubject) and base_dir is not None:
        blueprint_path, blueprint_digest = _resolve_blueprint(
            scenario.subject.blueprint, base_dir, name
        )
    return LoadedScenario(scenario, None, blueprint_path, blueprint_digest)


def _resolve_blueprint(reference: str, base_dir: Path, name: str) -> tuple[Path, str]:
    root = base_dir.resolve()
    path = (root / reference).resolve()
    where = "subject.blueprint"
    if not path.is_relative_to(root):
        raise ScenarioError(
            name, [ScenarioProblem(where, "must stay inside the scenario's directory")]
        )
    if not path.is_file():
        raise ScenarioError(name, [ScenarioProblem(where, f"no such file: {reference}")])
    if path.stat().st_size > MAX_BLUEPRINT_BYTES:
        raise ScenarioError(
            name, [ScenarioProblem(where, f"larger than {MAX_BLUEPRINT_BYTES} bytes")]
        )
    return path, f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"


def load_scenario(path: str | Path) -> LoadedScenario:
    """Load a ``.yaml``, ``.yml`` or ``.json`` scenario file.

    Raises:
        ScenarioError: If it cannot be read or is invalid.
    """
    file = Path(path)
    name = str(file)
    try:
        if file.stat().st_size > MAX_SCENARIO_BYTES:
            raise ScenarioError(
                name, [ScenarioProblem("", f"larger than {MAX_SCENARIO_BYTES} bytes")]
            )
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScenarioError(
            name, [ScenarioProblem("", f"cannot read file: {type(exc).__name__}")]
        ) from None
    loaded = load_scenario_text(
        text, base_dir=file.parent, name=name, as_json=file.suffix.lower() == ".json"
    )
    return LoadedScenario(loaded.scenario, file, loaded.blueprint_path, loaded.blueprint_digest)
