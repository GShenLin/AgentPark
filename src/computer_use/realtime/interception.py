"""Short-lived, actor-authored responses to camera-compensated motion."""
from __future__ import annotations

from dataclasses import dataclass
from math import sqrt

from pydantic import Field, model_validator

from .action_space import ActionChunk
from .policy import Contract
from .trajectory import Motion, Movement


class Intercept(Contract):
    """Local motion hypothesis, not a learned object identity."""
    x: float = Field(ge=0, le=1, description='Protected point, fraction across the viewport.')
    y: float = Field(ge=0, le=1, description='Fraction down the viewport.')
    radius: float = Field(gt=0, le=1, description='Radius in normalized viewport coordinates.')
    lead_ms: int = Field(default=250, ge=1, le=1000)
    cooldown_ms: int = Field(default=350, ge=0, le=30000)
    response: ActionChunk = Field(description='On predicted entry. Set preempt_movement to suspend travel.')
    after_clear: ActionChunk | None = Field(default=None, description=(
        'Optional follow-up on fresh clear observations after actual response. No auto-repeat.'))

    @model_validator(mode='after')
    def finite(self):
        if self.response.repeat or (self.after_clear and self.after_clear.repeat):
            raise ValueError('Intercept branches must be finite.')
        return self

    def controls_used(self):
        return self.response.controls_used() | (self.after_clear.controls_used() if self.after_clear else set())

    def entry(self, g: Movement) -> float | None:
        """First intersection time in ms along a relative velocity ray. No extrapolation past lead."""
        dx, dy = self.x-g.x, self.y-g.y
        radial = dx*g.vx + dy*g.vy
        if radial <= 0:
            return None
        outside = dx*dx + dy*dy - self.radius**2
        if outside <= 0:
            return 0.
        speed2 = g.vx*g.vx + g.vy*g.vy
        discriminant = radial*radial - speed2*outside
        if discriminant < 0:
            return None
        eta = 1000 * outside / (radial + sqrt(discriminant))
        return eta if eta <= self.lead_ms else None


@dataclass(frozen=True)
class Choice:
    reason: str
    chunk: ActionChunk
    evidence: dict


class Interception:
    """Owned by one actor policy. Only a fresh onset can arm another response."""

    def __init__(self, plan: Intercept):
        self.plan = plan
        self.last_ms: int | None = None
        self.previous: dict[int, Movement] = {}
        self.incoming: set[int] = set()
        self.next_ms = 0
        self.follow: dict | None = None
        self.clear = 0
        self.samples = self.onsets = 0

    def started(self, event: dict):
        self.next_ms = event['sample_ms'] + self.plan.cooldown_ms
        self.follow = event if self.plan.after_clear else None
        self.clear = 0

    def observe(self, motion: Motion, ms: int, *, loss: bool, available: bool) -> Choice | None:
        self.samples += 1
        if self.last_ms is None or not 0 < ms-self.last_ms <= 180 or motion.camera is None or not available:
            self.previous.clear()
            self.incoming.clear()
            self.follow = None
        self.last_ms = ms
        if motion.camera is None or not available:
            return None
        plan = self.plan
        candidates = []
        approaching = set()
        for g in motion.groups:
            eta = plan.entry(g)
            if eta is None:
                continue
            approaching.add(g.number)
            prev = self.previous.get(g.number)
            if not prev or g.age_ms <= prev.age_ms or g.number in self.incoming:
                continue
            # Reject track swaps, reversals and movement originating inside the protected area.
            dx, dy = plan.x-prev.x, plan.y-prev.y
            if (dx*dx + dy*dy > plan.radius**2 and dx*prev.vx + dy*prev.vy > 0
                    and g.vx*prev.vx + g.vy*prev.vy > 0):
                candidates.append((eta, g.number))
        self.previous = {g.number: g for g in motion.groups}
        self.incoming.intersection_update(approaching)
        self.incoming.update(number for _, number in candidates)
        if loss or approaching:
            self.clear = 0
        if loss:
            self.follow = None
            return None
        if candidates:
            self.onsets += 1
            self.follow = None
            if ms >= self.next_ms:
                eta, track = min(candidates)
                return Choice('intercept', plan.response, dict(track=track, eta_ms=round(eta, 1)))
        event = self.follow
        if not event or approaching:
            return None
        if event['state'] == 'active':
            return None
        dispatched = bool(event.get('presses') or event.get('shared_presses'))
        if (event['state'] != 'finished' or not dispatched or event.get('yielded')
                or ms > event['sample_ms'] + plan.response.duration_ms + plan.lead_ms + 180):
            self.follow = None
            return None
        self.clear += 1
        if self.clear >= 2:
            self.follow = None
            return Choice('after_clear', plan.after_clear, dict(response_frame=event['frame']))
        return None
