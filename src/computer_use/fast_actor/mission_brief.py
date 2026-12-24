"""Validated evidence and role assignments from the mission lead."""
from typing import Literal

from pydantic import Field

from ..realtime.policy import Contract
from .learning.mission_evidence import TrackedObjective
from .mission_navigation import Navigation


class ObjectiveReading(TrackedObjective):
    frame: int = Field(description='ID of the current frame showing the title, step and active marker together.')


class Brief(Contract):
    action: Literal['continue', 'revise', 'pause']
    evidence: str = Field(min_length=1, max_length=600)
    actor: str = Field(min_length=1, max_length=450)
    planner: str = Field(min_length=1, max_length=450)
    verifier: str = Field(min_length=1, max_length=450)
    review: str = Field(min_length=1, max_length=450)
    hypothesis: str = Field(min_length=1, max_length=450)
    counterexample: str = Field(max_length=450)
    frames: list[int] = Field(min_length=1)
    navigation: Navigation | None = None
    objective: ObjectiveReading | None = Field(default=None, description=(
        'Transcribe an actively tracked objective visible on a supplied frame. Return null unless the title, '
        'step and active tracking indicator are all visible together. Never infer from history.'))


class Report(Contract):
    phase: Literal['observe', 'replay']
    profile: str
    model: str
    time_ns: int
    frame_ids: list[int]
    brief: Brief
