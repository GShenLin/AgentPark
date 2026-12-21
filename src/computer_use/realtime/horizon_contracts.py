"""Prediction trials, readings and scheduled contacts."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from .action_space import ActionChunk
from .interception import Choice
from .move_clock import Forecast, GuardPlan
from .move_playbook import MoveCounter
from .policy import Contract


class Trial(Contract):
    rule: int = Field(ge=1, description='One available trial ID, for this drive only.')
    response: ActionChunk = Field(description='Your finite response when the named predictor fires.')

    @model_validator(mode='after')
    def valid(self):
        if self.response.repeat:
            raise ValueError('A prediction selects one finite response, never a repeating loop.')
        return self

    def authorize(self, controls, eligible: frozenset[int]):
        if self.rule not in eligible:
            raise ComputerUseError('No validated visual trial with that ID in this scene.')
        if not set(self.response.controls_used()).issubset(controls):
            raise ComputerUseError('Trial response exceeds the authorized controls.')


@dataclass(frozen=True)
class Reading:
    frame: int
    rule: int | None
    response: ActionChunk
    generation: int
    captured: float
    epoch: object
    choice: Choice | None = None
    sample_ms: int | None = None
    mechanic: int | None = None


@dataclass(frozen=True)
class Appointment:
    forecast: Forecast
    generation: int
    epoch: object
    due: float
    end: float
    lead: int
    plan: GuardPlan | MoveCounter | None = None
    per_move: bool = False


WRITER_TICK_MS = 8


class GuardJournal:
    """Retain evidence with the recorded frames, independently of scheduler lookback."""

    def __init__(self):
        self.recent = deque(maxlen=128)
        self.opportunities = deque()
        self.trials = deque()

    def offer(self, entry):
        self.recent.append(entry)
        self.opportunities.append(entry)

    def trim(self, first_frame):
        for events in (self.opportunities, self.trials):
            while events and events[0]['frame'] < first_frame:
                events.popleft()

    def snapshot(self, history, first_frame, last_frame):
        recent = tuple(history)
        known = {id(t) for t in recent}
        older = (t for t in tuple(self.trials) if id(t) not in known)
        return tuple(dict(t, presses=dict(t['presses'])) for t in (*older, *recent)
                     if first_frame <= t['frame'] <= last_frame)
