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
from ..limitation_memory import PREREQUISITE_LIMIT
from ..route_memory import SavedRoute
from ..route_trail import SavedTrail
from ..terminal_screen import MAX_TERMINAL_SCREENS, TerminalScreen
from .archive_lock import archive_file_lock, raise_with_cleanup_error
from .attempt_input_evidence import AttemptInputEvidence
from .contracts import Debrief, Prerequisite, Travel, dedupe_prerequisites
from .cue_memory import CueExample, EntryExample
from .detector_store import RuleSet
from .impact_store import (
    append_studies,
    impacts_path_for,
    invalidate_index,
    merge_studies,
    normalize_studies,
    rewrite_studies,
    rollback_append,
    stat_sig,
    sync_impacts,
)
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
    primary: BaseException | None = None
    try:
        temp.write_text(record.model_dump_json(indent=2), encoding='utf-8')
        os.replace(temp, path)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            temp.unlink(missing_ok=True)
        except BaseException as cleanup_exc:
            if primary is not None:
                raise_with_cleanup_error(primary, cleanup_exc, 'remove temp journal')
            raise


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
    input_evidence: list[AttemptInputEvidence] = Field(default_factory=list, max_length=10)
    references: list[Guide]
    meter: Meter | None = None
    journeys: list[Travel] = Field(default_factory=list, max_length=14)
    prerequisites: list[Prerequisite] = Field(default_factory=list, max_length=PREREQUISITE_LIMIT)
    incidents: list[IncidentLesson] = Field(default_factory=list, max_length=8)
    rules: RuleSet | None = None
    cue_examples: list[CueExample] = Field(default_factory=list, max_length=16)
    entry_examples: list[EntryExample] = Field(default_factory=list)
    places: list[str] = Field(default_factory=list, max_length=24)
    routes: list[SavedRoute] = Field(default_factory=list, max_length=48)
    trails: list[SavedTrail] = Field(default_factory=list, max_length=6)
    terminal_screens: list[TerminalScreen] = Field(default_factory=list, max_length=MAX_TERMINAL_SCREENS)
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
        ev_ids = [ev.attempt_id for ev in self.input_evidence]
        if len(set(ev_ids)) != len(ev_ids) or any(attempt_id > self.latest for attempt_id in ev_ids):
            raise ValueError('Saved input_evidence must have unique attempt_id <= latest.')
        return self


class Archive:
    """A profile and application share learned evidence, never approval to dispatch input."""

    def __init__(self, profile: Path | None, application: str):
        self.application = application
        self.impacts = ()
        self.path = profile.parent/'learning'/f'{application}.json' if profile else None
        self.impacts_path = impacts_path_for(self.path) if self.path else None

    def _read(self):
        journal = Journal.model_validate_json(self.path.read_bytes())
        if journal.application != self.application:
            raise ComputerUseError('Mismatched application history.')
        return journal

    def record_impacts(self, studies):
        # Called only on the replay dispatcher. The current attempt's mutable
        # strategy and the writer thread are never involved in the transaction.
        snapshots = normalize_studies(studies)
        with record_lock:
            if not self.path:
                combined = merge_studies({s.timing.evidence.key: s for s in self.impacts}, snapshots)
                self.impacts = tuple(combined.values())
                return False
            with archive_file_lock(self.path, create_parent=True):
                entry = sync_impacts(self.path, self.application, read_journal=lambda _p: self._read())
                new_items = []
                for item in snapshots:
                    key = item.timing.evidence.key
                    if key in entry.combined:
                        if entry.combined[key] != item:
                            raise ValueError('Conflicting replay for an existing impact.')
                    else:
                        new_items.append(item)
                log_sig = entry.log_sig
                log_offset = entry.log_offset
                appended_existed = False
                appended_start = 0
                if new_items:
                    try:
                        log_sig, log_offset, appended_existed, appended_start = append_studies(self.impacts_path, new_items)
                    except BaseException:
                        invalidate_index(self.path)
                        raise
                if not self.path.exists():
                    try:
                        write_record(self.path, Journal(application=self.application, latest=0, plan=None,
                                                        reviews=[], references=[]))
                    except BaseException as exc:
                        if new_items:
                            try:
                                rollback_append(self.impacts_path, existed=appended_existed, start_pos=appended_start)
                            except BaseException as cleanup_exc:
                                invalidate_index(self.path)
                                raise_with_cleanup_error(exc, cleanup_exc, 'rollback impact append')
                        invalidate_index(self.path)
                        raise
                    entry.journal_sig = stat_sig(self.path)
                    entry.journal_application = self.application
                    entry.legacy_impacts = {}
                if new_items:
                    entry.log_sig = log_sig
                    entry.log_offset = log_offset
                    for item in new_items:
                        key = item.timing.evidence.key
                        entry.log_impacts[key] = item
                        entry.combined[key] = item
                self.impacts = tuple(entry.combined.values())
                return True

    def restore(self, strategy: Strategy):
        if not self.path:
            return
        with record_lock:
            if not self.path.exists() and not self.impacts_path.exists():
                return
            with archive_file_lock(self.path, create_parent=False):
                journal = self._read() if self.path.exists() else None
                entry = sync_impacts(self.path, self.application, read_journal=lambda _p: self._read(), journal=journal)
                self.impacts = tuple(entry.combined.values())
        if journal is None or strategy.lessons:
            return
        strategy.number = journal.latest
        strategy.cue_examples = list(journal.cue_examples)
        strategy.entry_examples = list(journal.entry_examples)
        strategy.incidents.clear()
        strategy.incidents.extend(journal.incidents)
        strategy.prerequisites.clear()
        strategy.prerequisites.extend(dedupe_prerequisites(journal.prerequisites, limit=strategy.prerequisites.maxlen))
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
        strategy.terminal_screens = list(journal.terminal_screens)
        strategy.counts_per_revolution = journal.counts_per_revolution
        strategy.counts_per_half = journal.counts_per_half
        strategy.default_guard = journal.default_guard
        strategy.journeys.clear()
        strategy.journeys.extend(journal.journeys)
        ev_by_attempt = {ev.attempt_id: ev for ev in journal.input_evidence}
        for i, review in enumerate(journal.reviews, journal.latest-len(journal.reviews)+1):
            strategy.lessons.append(Lesson(i, review, (), input_evidence=ev_by_attempt.get(i)))
        for item in journal.references:
            strategy.answers[item.question] = item.model_dump(exclude={'question'})

    def save(self, strategy: Strategy):
        if not self.path:
            return
        references = [Guide(question=q, note=answer['note'], sources=answer['sources'])
                      for q, answer in strategy.answers.items()]
        input_evidence = [
            item.input_evidence for item in strategy.lessons
            if (item.input_evidence is not None
                and item.input_evidence.attempt_id == item.number
                and item.input_evidence.losses)
        ]
        journal = Journal(application=self.application, latest=strategy.number,
                          cue_examples=strategy.cue_examples,
                          entry_examples=strategy.entry_examples,
                          reviews=[item.debrief for item in strategy.lessons],
                          input_evidence=input_evidence,
                          references=references,
                          prerequisites=dedupe_prerequisites(strategy.prerequisites, limit=strategy.prerequisites.maxlen),
                          motor=strategy.detectors.motor, curriculum=strategy.curriculum,
                          rules=RuleSet.capture(strategy.detectors), incidents=list(strategy.incidents),
                          plan=strategy.plan, tracked=strategy.tracked, markers=list(strategy.markers),
                          places=list(strategy.places), meter=strategy.meter,
                          routes=list(strategy.routes),
                          trails=list(strategy.trails),
                          terminal_screens=list(strategy.terminal_screens),
                          counts_per_revolution=strategy.counts_per_revolution,
                          counts_per_half=strategy.counts_per_half,
                          default_guard=strategy.default_guard,
                          journeys=list(strategy.journeys))
        with record_lock, archive_file_lock(self.path, create_parent=True):
            # Preserve asynchronous work even across two sessions for one application.
            stored = None
            if self.path.exists():
                stored = self._read()
                if stored.latest > strategy.number:
                    raise ComputerUseError('A newer application journal superseded this review.')
            entry = sync_impacts(self.path, self.application, read_journal=lambda _p: self._read(), journal=stored)
            if stored is not None and stored.impacts:
                log_sig, log_offset = rewrite_studies(self.impacts_path, list(entry.combined.values()))
                entry.log_sig = log_sig
                entry.log_offset = log_offset
                entry.log_impacts = dict(entry.combined)
            write_record(self.path, journal.model_copy(update=dict(impacts=[])))
            entry.journal_sig = stat_sig(self.path)
            entry.journal_application = self.application
            if entry.legacy_impacts:
                entry.legacy_impacts = {}
                entry.combined = dict(entry.log_impacts)
            self.impacts = tuple(entry.combined.values())
