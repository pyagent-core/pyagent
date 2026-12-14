"""One attempt of a runtime in a process of its own, so that it can really die.

Run as ``python -m pyagent_conformance.runtime.subprocess_worker CONFIG.json``.
The config names a ``module:function`` that takes `RuntimeDeps`; it may be a
coroutine function.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import Field

from pyagent_conformance.models.base import Identifier, StrictModel
from pyagent_conformance.models.scenario import ConformanceScenario
from pyagent_conformance.runtime.context import Workspace, open_deps

if TYPE_CHECKING:
    from collections.abc import Callable

EXIT_USAGE = 64
EXIT_TARGET_FAILED = 70


class WorkerConfig(StrictModel):
    scenario: ConformanceScenario
    workspace: str
    adapter_name: Identifier
    adapter_version: str | None = None
    attempt: int = Field(ge=1)
    target: Identifier


def load_target(target: str) -> Callable[..., Any]:
    module_name, _, function_name = target.partition(":")
    if not module_name or not function_name:
        raise ValueError(f"target must be 'module:function', not {target!r}")
    function = getattr(importlib.import_module(module_name), function_name)
    if not callable(function):
        raise TypeError(f"{target!r} is not callable")
    return function  # type: ignore[no-any-return]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: subprocess_worker CONFIG.json", file=sys.stderr)
        return EXIT_USAGE
    try:
        config = WorkerConfig.model_validate_json(Path(argv[0]).read_bytes())
        target = load_target(config.target)
        deps = open_deps(
            config.scenario,
            Workspace(Path(config.workspace)),
            adapter_name=config.adapter_name,
            adapter_version=config.adapter_version,
            attempt=config.attempt,
            allow_terminate=True,
        )
    except Exception:
        traceback.print_exc()
        return EXIT_USAGE
    try:
        outcome = target(deps)
        if inspect.iscoroutine(outcome):
            asyncio.run(outcome)
    except BaseException:  # an injected cancellation is not an Exception
        traceback.print_exc()
        return EXIT_TARGET_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main())
