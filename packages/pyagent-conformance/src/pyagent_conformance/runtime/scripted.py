"""A model that says what the script says, in order, with no network."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import EvidenceAttachment

if TYPE_CHECKING:
    from collections.abc import Sequence

MODEL_CALLS = "model/calls"


class ScriptExhaustedError(RuntimeError):
    """The script has no response left for this call."""


@dataclass(frozen=True)
class ModelCall:
    """One call, by digest: neither the prompt nor the response is kept."""

    index: int
    input_digest: str
    output_digest: str | None
    error: str | None = None
    """Class name of the scripted exception, if the call raised one."""


class ScriptedModel:
    """Returns, or raises, the next item of the script on each call."""

    def __init__(self, responses: Sequence[str | Exception], *, repeat_last: bool = False) -> None:
        self._responses = tuple(responses)
        self._repeat_last = repeat_last
        self._calls: list[ModelCall] = []

    @property
    def call_count(self) -> int:
        return len(self._calls)

    @property
    def calls(self) -> tuple[ModelCall, ...]:
        return tuple(self._calls)

    def complete(self, prompt: str) -> str:
        index = len(self._calls)
        if index < len(self._responses):
            item = self._responses[index]
        elif self._repeat_last and self._responses:
            item = self._responses[-1]
        else:
            raise ScriptExhaustedError(
                f"the script has {len(self._responses)} response(s) but call {index + 1} was made"
            )
        if isinstance(item, Exception):
            self._calls.append(ModelCall(index, digest(prompt), None, type(item).__name__))
            raise item
        self._calls.append(ModelCall(index, digest(prompt), digest(item)))
        return item

    def to_attachment(self) -> EvidenceAttachment:
        content: list[Any] = [
            {
                "index": c.index,
                "input_digest": c.input_digest,
                "output_digest": c.output_digest,
                "error": c.error,
            }
            for c in self._calls
        ]
        return EvidenceAttachment(
            name=MODEL_CALLS,
            media_type="application/json",
            content_digest=digest(content),
            content=content,
        )
