"""Attribute actual presses to a contiguous observation of unchanged goal bars."""
from __future__ import annotations

from .gauge import NoDepletionResponse


class GaugeAttempts:
    """No input scheduling: only measurements and eligibility for an actor-authored response."""

    def __init__(self, rule: NoDepletionResponse | None):
        self.rule = rule
        self.spent = False
        self.since: float | None = None
        self.first: float | None = None
        self.presses: dict[str, int] = {}
        self.samples = self.base_count = 0

    def observe(self, captured: float, *, visible: bool, dropped: bool, moved: bool):
        if dropped:
            self.spent = False
        if not visible or dropped or moved:
            self.first = self.since = None
            self.presses.clear()
            self.samples = self.base_count = 0
        if visible:
            if self.since is None:
                self.since = captured
            self.samples += 1

    def press(self, key, now: float, *, base: bool):
        if self.since is None:
            return
        self.presses[key] = self.presses.get(key, 0) + 1
        if base and self.rule and self.rule.control == key:
            if self.first is None:
                self.first = now
            self.base_count += 1

    def due(self, captured: float) -> bool:
        return bool(self.rule and not self.spent and self.first is not None
                    and self.base_count >= self.rule.min_presses
                    and (captured - self.first)*1000 >= self.rule.after_ms)

    def snapshot(self, now: float) -> dict:
        if self.since is None:
            return {}
        result = dict(ms=round((now-self.since)*1000), presses=dict(self.presses), frames=self.samples)
        if self.rule and self.first is not None:
            result.update(monitored=self.rule.control, base_presses=self.base_count, responded=self.spent)
        return result
