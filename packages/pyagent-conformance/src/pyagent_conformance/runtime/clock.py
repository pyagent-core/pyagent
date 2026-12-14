"""A logical clock: time is a count of things that happened, never a wall clock."""

from __future__ import annotations


class LogicalClock:
    """Monotonic integer time, resumable after a restart from its last value."""

    def __init__(self, start: int = 0) -> None:
        if start < 0:
            raise ValueError("logical time cannot be negative")
        self._now = start

    @property
    def now(self) -> int:
        """The next value `tick` will return."""
        return self._now

    def tick(self) -> int:
        value = self._now
        self._now += 1
        return value

    def advance(self, steps: int) -> None:
        """Skip ahead, for example to model a delay without sleeping."""
        if steps < 0:
            raise ValueError("a logical clock cannot go backwards")
        self._now += steps
