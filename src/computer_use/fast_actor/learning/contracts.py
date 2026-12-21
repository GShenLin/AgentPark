"""Planning and opt-in boundaries. A reviewer can propose sensors, never choose a device action."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from ...realtime.policy import Contract
from ...realtime.resource_signal import Resource
from ...realtime.visual_pattern import Design


class PublicGuide(Contract):
    """Optional, separate authorization for following public references by indexed topic."""
    title: str = Field(min_length=1, max_length=100, description='Public game title only. No task or screen text.')
    lookups: int = Field(ge=1, description='Maximum additional public topic searches across the run.')

    @model_validator(mode='after')
    def valid(self):
        if not self.title.strip() or not self.title.isprintable():
            raise ValueError('A public title must be printable and non-empty.')
        return self


class LearningOptions(Contract):
    teachings: list[str] = Field(default_factory=list, description=(
        'Player-reported mechanics or corrections from between runs for this application. '
        'Forward as hypotheses even if already mentioned in the goal. Never include unrelated chat.'))
    resource: Resource | None = None
    public_questions: list[str] = Field(default_factory=list, max_length=12, description=(
        'Pre-authorized PUBLIC guide queries. The reviewer can select a question number only.'))
    public_guide: PublicGuide | None = Field(default=None, description=(
        'Only with permission for public guide follow-ups. The planner may choose numbered entries from '
        'a separate index of cited answers seeded by public_questions. No private gameplay text in queries.'))
    rounds: int = Field(default=1, ge=1, description='Maximum attempts including the first.')
    round_sec: int | None = Field(default=None, ge=5, description='Optional input time limit for each individual attempt.')

    @model_validator(mode='after')
    def valid(self):
        if any(not note.strip() for note in self.teachings):
            raise ValueError('Player teaching must be non-empty.')
        if any(not q.strip() for q in self.public_questions):
            raise ValueError('Public questions must be non-empty.')
        if self.public_guide and not self.public_questions:
            raise ValueError('Public follow-ups require explicit seed questions.')
        if len(set(self.public_questions)) != len(self.public_questions):
            raise ValueError('Repeated research question.')
        return self


class Crossing(Contract):
    place: str = Field(min_length=1, max_length=80)
    milestone: str = Field(min_length=1, max_length=100)
    attribution: Literal['player', 'mixed', 'agent', 'unknown'] = 'unknown'


class Travel(Contract):
    """Observed transitions within an attempt. No inference of adjacency between attempts."""
    path: list[Crossing] = Field(min_length=1, max_length=24)


class Stage(Contract):
    objective: str = Field(min_length=1, max_length=240)
    tactic: str = Field(min_length=1, max_length=320)
    verify: str = Field(min_length=1, max_length=240)
    abandon_if: str = Field(min_length=1, max_length=240)


class Prerequisite(Contract):
    place: str = Field(max_length=80)
    limitation: str = Field(min_length=1, max_length=100)
    evidence: str = Field(max_length=180)


class Encounter(Contract):
    actor: str = Field(min_length=1, max_length=64)
    first: int = Field(ge=0, description='Shown frame where the motion starts.')
    last: int = Field(ge=0, description='Shown later frame of contact, miss or loss of sight.')
    sequence: str = Field(min_length=1, max_length=240)
    result: Literal['contact', 'miss', 'unclear']
    confidence: Literal['weak', 'clear']

    @model_validator(mode='after')
    def valid(self):
        if self.first >= self.last:
            raise ValueError(
                f'A sequence requires distinct, ordered evidence frames '
                f'(got first={self.first}, last={self.last}; MUST satisfy first < last '
                f'using two DIFFERENT displayed_frame_ids, or omit single-frame events from encounters).'
            )
        return self


class Debrief(Contract):
    outcome: Literal['defeat', 'checkpoint', 'advancing', 'obstructed', 'uncertain']
    evidence_frame: int = Field(ge=0)
    evidence: str = Field(min_length=1, max_length=320)
    hypothesis: str = Field(min_length=1, max_length=360)
    uncertainty: str = Field(max_length=280)
    encounters: list[Encounter] = Field(max_length=8)
    change: str = Field(max_length=280, description='Specific change for next trial, empty if none.')
    plan: Stage
    designs: list[Design]
    public_question: int | None = Field(ge=0)
    resume: bool = Field(description='Useful new experiment or verified continuation within the authorized objective.')

    def check(self, frames: set[int], questions: set[int]):
        bad: list[tuple[str, int]] = []
        if self.evidence_frame not in frames:
            bad.append(('evidence_frame', self.evidence_frame))
        for i, item in enumerate(self.encounters):
            if item.first not in frames:
                bad.append((f'encounters[{i}].first', item.first))
            if item.last not in frames:
                bad.append((f'encounters[{i}].last', item.last))
        for i, item in enumerate(self.designs):
            if item.example not in frames:
                bad.append((f'designs[{i}].example', item.example))
            if item.contact not in frames:
                bad.append((f'designs[{i}].contact', item.contact))
        if bad:
            displayed = sorted(frames)
            invalid = sorted({val for _, val in bad})
            hints = [
                f'{field}={val} (nearest valid={min(displayed, key=lambda x: abs(x - val))})'
                if displayed else f'{field}={val}'
                for field, val in bad[:6]
            ]
            raise ValueError(
                f'Review cites frames not supplied to the reviewer. Invalid={invalid}: {", ".join(hints)}. '
                f'ONLY use displayed_frame_ids={displayed} (or omit optional encounter/design items).'
            )
        if self.public_question is not None and self.public_question not in questions:
            raise ValueError(
                f'Review selected an unknown or already researched question. '
                f'Allowed public_question={sorted(questions)} or null.'
            )
        if self.resume and not self.change.strip():
            raise ValueError('A new attempt requires a concrete experiment.')
