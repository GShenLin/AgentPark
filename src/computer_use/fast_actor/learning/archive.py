"""Atomic task evidence and visual detector state. Never stores input authorization."""
from __future__ import annotations

import os
from pathlib import Path
from threading import RLock
from uuid import uuid4

from pydantic import Field, model_validator

from ...contracts import ComputerUseError
from ...realtime.move_clock import GuardPlan
from ...realtime.observed_meter import Meter
from ...realtime.phase_match import Study
from ...realtime.policy import Contract
from ..route_memory import SavedRoute
from ..route_trail import SavedTrail
from .contracts import Debrief, Prerequisite, Travel
from .cue_memory import CueExample, EntryExample
from .detector_store import RuleSet
from .planning import Plan
from .motor_learning import MotorMemory
from .teaching import Curriculum
from .incident_review import IncidentLesson
from .mission_evidence import Landmark, TrackedObjective
from .strategy import Lesson, Strategy


record_lock = RLock()


def write_record(path: Path, record: Contract):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f'.{uuid4().hex}.tmp')
    try:
        temp.write_text(record.model_dump_json(indent=2), encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Citation(Contract):
    title: str = Field(min_length=1)
    url: str = Field(pattern=r'^https?://')


class Guide(Contract):
    question: str
    note: str = Field(min_length=1)
    sources: list[Citation] = Field(min_length=1)


class Journal(Contract):
    motor: MotorMemory = Field(default_factory=MotorMemory)
    curriculum: Curriculum = Field(default_factory=Curriculum)
    application: str
    impacts: list[Study] = Field(default_factory=list)
    latest: int = Field(ge=0)
    plan: Plan | None
    tracked: TrackedObjective | None = None
    markers: list[Landmark] = Field(default_factory=list, max_length=12)
    reviews: list[Debrief] = Field(max_length=10)
    references: list[Guide]
    meter: Meter | None = None
    journeys: list[Travel] = Field(default_factory=list, max_length=14)
    prerequisites: list[Prerequisite] = Field(default_factory=list, max_length=12)
    incidents: list[IncidentLesson] = Field(default_factory=list, max_length=8)
    rules: RuleSet | None = None
    cue_examples: list[CueExample] = Field(default_factory=list, max_length=16)
    entry_examples: list[EntryExample] = Field(default_factory=list)
    places: list[str] = Field(default_factory=list, max_length=24)
    routes: list[SavedRoute] = Field(default_factory=list, max_length=48)
    trails: list[SavedTrail] = Field(default_factory=list, max_length=6)
    counts_per_revolution: int | None = Field(default=None, ge=200, le=50000)
    counts_per_half: int | None = Field(default=None, ge=80, le=900)
    default_guard: GuardPlan | None = None

    @model_validator(mode='after')
    def check(self):
        if (any(s.timing is None for s in self.impacts)
                or len({s.timing.evidence.key for s in self.impacts}) != len(self.impacts)):
            raise ValueError('Every stored impact needs a unique timing record.')
        if self.latest < len(self.reviews):
            raise ValueError('More saved reviews than completed attempts.')
        return self


class Archive:
    """A profile and application share learned evidence, never approval to dispatch input."""

    def __init__(self, profile: Path | None, application: str):
        self.application = application
        self.impacts = ()
        self.path = profile.parent/'learning'/f'{application}.json' if profile else None

    def _read(self):
        journal = Journal.model_validate_json(self.path.read_bytes())
        if journal.application != self.application:
            raise ComputerUseError('Mismatched application history.')
        return journal

    def record_impacts(self, studies):
        # Called only on the replay dispatcher. The current attempt's mutable
        # strategy and the writer thread are never involved in the transaction.
        snapshots = []
        for study in studies:
            if not study.timing:
                raise ValueError('Impact has no timing assessment.')
            # Preserve the phase actually used for this proposal. Other concurrent
            # tracks remain hypotheses in the current clip for visual review.
            anchor = study.timing.anchor_frame
            chosen = next((v for v in study.candidates if v.anchor == anchor), None)
            if anchor is not None and chosen is None:
                raise ValueError('Impact anchor does not reference a replay phase.')
            snapshots.append(study.model_copy(update=dict(candidates=[chosen] if chosen else [])))
        with record_lock:
            journal = (self._read() if self.path and self.path.exists()
                       else Journal(application=self.application, latest=0, plan=None, reviews=[], references=[],
                                    impacts=list(self.impacts)))
            combined = {s.timing.evidence.key: s for s in journal.impacts}
            for item in snapshots:
                key = item.timing.evidence.key
                if key in combined and combined[key] != item:
                    raise ValueError('Conflicting replay for an existing impact.')
                combined[key] = item
            if self.path:
                write_record(self.path, journal.model_copy(update=dict(impacts=list(combined.values()))))
            self.impacts = tuple(combined.values())
            return self.path is not None

    def restore(self, strategy: Strategy):
        if not self.path or not self.path.exists():
            return
        with record_lock:
            journal = self._read()
            self.impacts = tuple(journal.impacts)
        if strategy.lessons:
            return
        strategy.number = journal.latest
        strategy.cue_examples = list(journal.cue_examples)
        strategy.entry_examples = list(journal.entry_examples)
        strategy.incidents.clear()
        strategy.incidents.extend(journal.incidents)
        strategy.prerequisites.clear()
        strategy.prerequisites.extend(journal.prerequisites)
        strategy.plan = journal.plan
        strategy.tracked = journal.tracked
        strategy.markers = tuple(journal.markers)
        if journal.meter:
            strategy.meter = journal.meter
            if journal.rules:
                strategy.detectors = journal.rules.restore()
        strategy.detectors.motor = journal.motor
        strategy.curriculum = journal.curriculum
        strategy.places.clear()
        strategy.places.extend(journal.places)
        strategy.routes = list(journal.routes)
        strategy.trails = list(journal.trails)
        strategy.counts_per_revolution = journal.counts_per_revolution
        strategy.counts_per_half = journal.counts_per_half
        strategy.default_guard = journal.default_guard
        strategy.journeys.clear()
        strategy.journeys.extend(journal.journeys)
        for i, review in enumerate(journal.reviews, journal.latest-len(journal.reviews)+1):
            strategy.lessons.append(Lesson(i, review, ()))
        for item in journal.references:
            strategy.answers[item.question] = item.model_dump(exclude={'question'})

    def save(self, strategy: Strategy):
        if not self.path:
            return
        references = [Guide(question=q, note=answer['note'], sources=answer['sources'])
                      for q, answer in strategy.answers.items()]
        journal = Journal(application=self.application, latest=strategy.number,
                          cue_examples=strategy.cue_examples,
                          entry_examples=strategy.entry_examples,
                          reviews=[item.debrief for item in strategy.lessons], references=references,
                          prerequisites=list(strategy.prerequisites),
                          motor=strategy.detectors.motor, curriculum=strategy.curriculum,
                          rules=RuleSet.capture(strategy.detectors), incidents=list(strategy.incidents),
                          plan=strategy.plan, tracked=strategy.tracked, markers=list(strategy.markers),
                          places=list(strategy.places), meter=strategy.meter,
                          routes=list(strategy.routes),
                          trails=list(strategy.trails),
                          counts_per_revolution=strategy.counts_per_revolution,
                          counts_per_half=strategy.counts_per_half,
                          default_guard=strategy.default_guard,
                          journeys=list(strategy.journeys))
        with record_lock:
            # Preserve asynchronous work even across two sessions for one application.
            if self.path.exists():
                stored = self._read()
                if stored.latest > strategy.number:
                    raise ComputerUseError('A newer application journal superseded this review.')
                self.impacts = tuple(stored.impacts)
            write_record(self.path, journal.model_copy(update=dict(impacts=list(self.impacts))))
