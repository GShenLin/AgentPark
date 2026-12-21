"""Portable visual rules. No executable code or input authorization in the archive."""
from __future__ import annotations

from base64 import b64decode, b64encode
from typing import Literal

import numpy as np
from pydantic import Field, model_validator

from ...realtime.anticipation import Condition, Rule
from ...realtime.policy import Contract
from ...realtime.temporal_pattern import Template
from ...realtime.visual_pattern import Design, Pattern
from .field_trials import Candidate, DetectorBank
from .replay import Score


class Matrix(Contract):
    shape: tuple[int, ...]
    dtype: Literal['uint8', 'float32', 'float64']
    data: str

    @classmethod
    def encode(cls, array):
        return cls(shape=array.shape, dtype=str(array.dtype), data=b64encode(array.tobytes()).decode('ascii'))

    def decode(self):
        if not self.shape or min(self.shape) <= 0:
            raise ValueError('Invalid visual feature dimensions.')
        values = np.frombuffer(b64decode(self.data, validate=True), dtype=self.dtype)
        if not np.isfinite(values).all():
            raise ValueError('Non-finite visual feature.')
        return values.reshape(self.shape).copy()


class SavedCandidate(Contract):
    design: Design
    template: Matrix | None
    color_floor: tuple[int, int] | None
    transition: tuple[Matrix, Matrix] | None
    number: int = Field(gt=0)
    condition: Condition
    threshold: float
    cooldown_ms: int = Field(ge=0)
    min_lead_ms: int
    horizon_ms: int
    training: Score
    origin: str
    tested: set[str]
    validated: int = Field(ge=0)
    negative_ms: int = Field(ge=0)
    results: list[dict]

    @classmethod
    def capture(cls, c: Candidate):
        r = c.rule
        p = r.pattern
        t = p.transition
        return cls(design=p.design, number=r.number, condition=r.condition, threshold=float(r.threshold),
                   cooldown_ms=r.cooldown_ms, min_lead_ms=r.min_lead_ms, horizon_ms=r.horizon_ms,
                   template=Matrix.encode(p.template) if p.template is not None else None,
                   color_floor=p.color_floor,
                   transition=(Matrix.encode(t.appearance), Matrix.encode(t.change)) if t else None,
                   training=c.training, origin=c.origin, tested=c.tested, validated=c.validated,
                   negative_ms=c.negative_ms, results=c.results)

    @model_validator(mode='after')
    def check(self):
        if self.validated > len(self.tested) or self.origin in self.tested:
            raise ValueError('Invalid validation history.')
        if (self.design.method == 'pose') != (self.template is not None):
            raise ValueError('Invalid pose template.')
        return self

    def restore(self):
        patch = self.template.decode() if self.template else None
        transition = Template(*(v.decode() for v in self.transition)) if self.transition else None
        pattern = Pattern(self.design, patch, self.color_floor, transition)
        rule = Rule(self.number, pattern, self.condition, self.threshold,
                    self.cooldown_ms, self.min_lead_ms, self.horizon_ms)
        return Candidate(rule, self.training, self.origin, set(self.tested),
                         self.validated, self.negative_ms, results=list(self.results))


class RuleSet(Contract):
    latest: int = Field(ge=0)
    candidates: list[SavedCandidate]
    failures: list[dict]

    @classmethod
    def capture(cls, bank):
        return cls(latest=bank.next_rule, candidates=[SavedCandidate.capture(c) for c in bank.candidates],
                   failures=list(bank.failures))

    def restore(self):
        bank = DetectorBank(next_rule=self.latest)
        bank.failures.extend(self.failures)
        bank.candidates = [c.restore() for c in self.candidates]
        if len({c.rule.number for c in bank.candidates}) != len(bank.candidates):
            raise ValueError('Duplicate rule in visual archive.')
        return bank
