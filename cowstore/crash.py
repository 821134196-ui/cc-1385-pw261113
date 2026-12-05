"""Crash injection harness.

A ``CrashPoint`` is armed with one named point (optionally after N hits).
When hit it raises :class:`CrashInjected` (or "torn" is returned by journal
append hooks).  Every public operation takes an optional ``crash`` callable
``f(point_name) -> optional action``; returning ``"torn"`` asks the journal to
half-write, returning ``"crash"``/``"raise"`` raises, anything else continues.
"""

from __future__ import annotations

from typing import Optional

from .journal import CrashInjected


class CrashPlan:
    """Arm a crash at ``point``, after ``skip`` prior hits of that point."""

    def __init__(self, point: str, skip: int = 0) -> None:
        self.point = point
        self.skip = skip
        self.hits = 0
        self.fired = False

    def __call__(self, point: str) -> Optional[str]:
        if self.fired or point != self.point:
            return None
        self.hits += 1
        if self.hits <= self.skip:
            return None
        self.fired = True
        raise CrashInjected(f"crash injected at {point}")

    def maybe_torn(self, point: str) -> Optional[str]:
        if self.fired or point != self.point:
            return None
        self.hits += 1
        if self.hits <= self.skip:
            return None
        self.fired = True
        return "torn"
