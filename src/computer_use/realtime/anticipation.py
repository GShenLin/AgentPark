"""Causal trigger state shared by the offline scorer and the live local selector."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from math import hypot
from typing import Literal

from .visual_pattern import ObjectReader, ObjectSignal, Pattern

Condition = Literal['present', 'growth', 'moving', 'drop', 'transition']


@dataclass(frozen=True)
class Prediction:
    rule: int
    frame: int
    at_ms: int
    score: float
    center: tuple[float, float] | None


@dataclass(frozen=True)
class Rule:
    number: int
    pattern: Pattern
    condition: Condition
    threshold: float
    cooldown_ms: int
    min_lead_ms: int
    horizon_ms: int

    def __post_init__(self):
        if (self.condition == 'transition') != (self.pattern.transition is not None):
            raise ValueError('A transition requires a grounded sequence and its matching trigger.')

    def describe(self):
        spec = self.pattern.design
        return dict(id=self.number, subject=spec.subject, method=spec.method,
                    condition=self.condition, prediction=spec.prediction, threshold=round(self.threshold, 8),
                    cooldown_ms=self.cooldown_ms, lead_window_ms=[self.min_lead_ms, self.horizon_ms])


def strength(signal: ObjectSignal, condition: Condition) -> float:
    if condition == 'transition' and signal.age_ms <= 0:
        return 0.
    if condition == 'growth':
        return signal.score * min(3., max(0., (signal.growth or 1.)-1.))
    if condition == 'moving':
        return signal.score * min(1., hypot(*signal.velocity) if signal.velocity else 0.)
    return signal.score


class Trigger:
    """One onset per continuous event. Missing frames cannot complete an earlier match."""
    def __init__(self, rule: Rule):
        self.rule = rule
        self.reset()

    def reset(self):
        self.active = False
        self.last_signal = self.last_event = None
        # A transition already encodes a full three-frame sequence. Drops are confirmed upstream.
        self.window = deque(maxlen=1 if self.rule.condition in ('drop', 'transition') else 2)

    def observe(self, frame: int, ms: int, signal: ObjectSignal) -> Prediction | None:
        if self.last_signal is not None and not 0 < ms-self.last_signal <= 180:
            self.reset()
        self.last_signal = ms
        value = strength(signal, self.rule.condition)
        if value < self.rule.threshold:
            self.active = False
            self.window.clear()
            return None
        # Require a single tracked object across samples, not unrelated flashes.
        if self.rule.pattern.design.method in ('color_cluster', 'pose') and signal.age_ms == 0:
            self.window.clear()
        self.window.append(value)
        if self.active or len(self.window) < self.window.maxlen:
            return None
        self.active = True
        if self.last_event is not None and ms-self.last_event < self.rule.cooldown_ms:
            return None
        self.last_event = ms
        return Prediction(self.rule.number, frame, ms, round(min(self.window), 8), signal.center)


class Predictor:
    def __init__(self, rule: Rule):
        self.reader = ObjectReader(rule.pattern)
        self.trigger = Trigger(rule)

    def reset(self):
        self.reader.reset()
        self.trigger.reset()

    def observe(self, frame: int, ms: int, bgr, motion, loss, *, view=None):
        signal = self.reader.observe(bgr, ms, motion, loss, view=view)
        return signal, self.trigger.observe(frame, ms, signal)
