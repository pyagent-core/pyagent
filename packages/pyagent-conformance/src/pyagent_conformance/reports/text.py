"""Plain text helpers shared by the Markdown, JUnit and console reports."""

from __future__ import annotations

import re

MAX_MESSAGE = 400
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

STATUS_ORDER = ("fail", "error", "warn", "skip", "pass")


def clean(text: str, limit: int = MAX_MESSAGE) -> str:
    """One line, no control characters, and no longer than ``limit``."""
    one_line = " ".join(_CONTROL.sub("", text).split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"
