"""Scoped history of triggered entry policies and actor-reserved visual reactions."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from threading import Lock
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from ..realtime.action_space import ActionChunk, ChunkAction
from ..realtime.color_cues import ColorCue
from ..realtime.drive_contracts import Drive
from ..realtime.gauge import GaugeTrigger, NoDepletionResponse, RemainingBar
from ..realtime.icon_watch import IconCatalog
from ..realtime.policy import Box, Contract
from .route_memory import RouteMemory
from .spatial import MapMemory


class Recall(Contract):
    slot: int = Field(ge=0)
    phase: Literal['approach', 'arm', 'active', 'loop'] = Field(description=(
        'approach repeats recorded approach and arms the bar. arm uses a new sibling drive instead. '
        'active starts the response now (use active if supplying a replacement action). '
        'loop starts ONLY the saved repeating part, skipping the opener — MUST omit action when phase=loop.'))
    action: ActionChunk | None = Field(default=None, description=(
        'Replace the entire action sequence (ONLY for approach, arm, or active — FORBIDDEN when phase=loop). '
        'Omit to explicitly select the recorded one.'))
    prelude: list[ChunkAction] | None = Field(default=None, max_length=16,
        description='Only for phase=approach. [] removes previous steps. For phase=arm omit this and use drive.chunk.')
    gauge_regions: list[Box] | None = Field(default=None, min_length=1, description=(
        'For approach or arm, replace all monitored bars with this layout. Use distinct regions '
        'for simultaneous bars. Omit to retain the saved layout.'))
    remaining_bar: RemainingBar | None = Field(default=None, description=(
        'For approach or arm, nominate a new position if multiple gauges collapse into one. '
        'Changing gauge_regions clears any old relocation rule.'))
    on_no_depletion: NoDepletionResponse | None = Field(default=None, description=(
        'For approach or arm, or active/loop while already tracking depletion, respond once to '
        'ineffective presses. A new action removes the saved rule unless also specified here.'))
    bind_cues_to_gauge: bool = Field(default=False, description=(
        'Require a confirmed visible goal bar for all selected cues, including additions. '
        'For active or loop this requires an already entered bar.'))
    keep_cues: bool = True
    omit_cues: list[int] = Field(default_factory=list, max_length=8,
        description='Zero-based indices to drop from the record before prepending add_cues.')
    add_cues: list[ColorCue] = Field(default_factory=list, max_length=8,
        description='Additional local cues, checked first. Up to eight total including retained cues.')

    @model_validator(mode='after')
    def validate_prelude(self):
        if (self.gauge_regions or self.remaining_bar) and self.phase not in ('approach', 'arm'):
            raise ValueError('Changing the entry layout requires approach or arm.')
        if self.gauge_regions is not None:
            if len(set(self.gauge_regions)) != len(self.gauge_regions):
                raise ValueError('Repeated entry region.')
        if self.phase == 'loop' and self.action is not None:
            raise ValueError('loop selects the saved repeating section. Use active to replace the sequence.')
        if self.prelude is not None and self.phase != 'approach':
            raise ValueError('A prelude requires the approach phase.')
        if self.prelude:
            ActionChunk(steps=self.prelude)
        if self.omit_cues and (not self.keep_cues or min(self.omit_cues) < 0
                               or len(set(self.omit_cues)) != len(self.omit_cues)):
            raise ValueError('Use distinct non-negative omit_cues indices with keep_cues.')
        return self

    def resolve(self, records: tuple[Drive, ...], approach: Drive | None = None) -> Drive:
        if (self.phase == 'arm') != (approach is not None):
            raise ComputerUseError('Only arm requires a new approach drive.')
        if self.slot >= len(records):
            raise ComputerUseError('No matching actor policy in this session and viewport.')
        source = records[self.slot]
        if self.omit_cues and max(self.omit_cues) >= len(source.cues):
            raise ComputerUseError('No such cue in the selected record.')
        kept = [c for i, c in enumerate(source.cues) if i not in self.omit_cues] if self.keep_cues else []
        cues = self.add_cues + kept
        if self.bind_cues_to_gauge:
            cues = [cue.model_copy(update=dict(during_gauge=True)) for cue in cues]
        if len(cues) > 8:
            raise ComputerUseError('Selection exceeds the eight-cue policy capacity.')
        action = self.action or source.on_gauge.action
        if self.phase == 'loop':
            if not action.repeat:
                raise ComputerUseError('This recorded sequence has no repeating section.')
            return Drive(view='pan', keys=[], cues=cues, chunk=action.loop_only(),
                         on_no_depletion=self.on_no_depletion)
        if self.phase == 'active':
            return Drive(view='pan', keys=[], cues=cues, chunk=action, on_no_depletion=self.on_no_depletion)
        layout = source.on_gauge.model_dump()
        layout.update(action=action)
        response = self.on_no_depletion
        if not self.action and response is None:
            response = source.on_no_depletion
        if self.gauge_regions is not None:
            first, *others = self.gauge_regions
            layout.update(region=first, additional_regions=others, remaining_bar=None)
        if self.remaining_bar is not None:
            layout.update(remaining_bar=self.remaining_bar)
        trigger = GaugeTrigger.model_validate(layout)
        if approach is not None:
            if approach.on_gauge or approach.cues or approach.on_no_depletion:
                raise ComputerUseError('arm uses the recorded trigger and cues. Edit them through recall.')
            return Drive.model_validate({**approach.model_dump(), 'on_gauge': trigger,
                                         'on_no_depletion': response, 'cues': cues})
        chunk = source.chunk
        if self.prelude is not None:
            chunk = ActionChunk(steps=self.prelude) if self.prelude else None
        return Drive.model_validate({**source.model_dump(), 'on_gauge': trigger, 'cues': cues,
                                     'on_no_depletion': response, 'chunk': chunk})


@dataclass(frozen=True)
class Scene:
    owner: str
    window: tuple
    viewport: tuple
    controls: frozenset[str]

    @classmethod
    def from_view(cls, owner, view):
        return cls.from_scope(owner, view.window, view.scope)

    @classmethod
    def from_scope(cls, owner, window, scope):
        identity = tuple(window[k] for k in ('id', 'pid', 'process_started', 'app'))
        return cls(owner, identity, (scope.area, scope.anchor, scope.status_region), frozenset(scope.controls))


class LiveMemory:
    """Scope is a single agent, window lifetime, viewport and input authorization."""

    def __init__(self):
        self._lock = Lock()
        self._scene: Scene | None = None
        self._records: tuple[Drive, ...] = ()
        self._cue_scene: Scene | None = None
        self._cues: tuple[ColorCue, ...] = ()
        self._icon_scene: Scene | None = None
        self._icons = IconCatalog()
        self._map_scene: Scene | None = None
        self._maps = MapMemory()
        self._route_scene: Scene | None = None
        self._routes = RouteMemory()
        self._strategy_key = self._strategy = self._revision = None
        self._applications = {}

    def bindings(self, window, profile):
        from .learning.bindings import application_id, ControlMemory
        key = application_id(window), profile
        with self._lock:
            if key not in self._applications:
                self._applications[key] = ControlMemory(*key)
            return self._applications[key]

    def acquire_strategy(self, scene: Scene, options):
        from .learning.strategy import Strategy
        key = (scene, options.resource)
        with self._lock:
            if key != self._strategy_key:
                self._strategy_key = key
                self._strategy = Strategy()
            self._revision = object()
            return self._revision, deepcopy(self._strategy)

    def save_strategy(self, revision, strategy, *, archive=None):
        with self._lock:
            if revision is not self._revision:
                raise ComputerUseError('A newer attempt superseded this strategy.')
            # Never expose a newer lesson locally if its durable write failed.
            snapshot = deepcopy(strategy)
            if archive is not None:
                archive.save(snapshot)
            self._strategy = snapshot

    def routes(self, scene: Scene) -> RouteMemory:
        with self._lock:
            if self._route_scene != scene:
                self._routes = RouteMemory()
                self._route_scene = scene
            return self._routes

    def maps(self, scene: Scene) -> MapMemory:
        with self._lock:
            if self._map_scene != scene:
                self._maps = MapMemory()
                self._map_scene = scene
            return self._maps

    def read(self, scene: Scene) -> tuple[Drive, ...]:
        with self._lock:
            if scene != self._scene:
                return ()
            return tuple(d.model_copy(deep=True) for d in self._records)

    def record(self, scene: Scene, drive: Drive):
        if drive.on_gauge is None:
            raise ValueError('Expected an actor-authored entry policy.')
        with self._lock:
            previous = self._records if self._scene == scene else ()
            self._scene = scene
            self._records = (drive.model_copy(deep=True), *(d for d in previous if d != drive))[:3]

    def save_cues(self, scene: Scene, cues: list[ColorCue]):
        with self._lock:
            self._cue_scene = scene
            self._cues = tuple(c.model_copy(deep=True) for c in cues)

    def saved_cues(self, scene: Scene) -> list[ColorCue]:
        with self._lock:
            return [c.model_copy(deep=True) for c in self._cues] if scene == self._cue_scene else []

    def save_icons(self, scene: Scene, catalog: IconCatalog):
        with self._lock:
            self._icon_scene, self._icons = scene, catalog

    def bind(self, scene: Scene, plan):
        with self._lock:
            plan.icons = self._icons if self._icon_scene == scene else IconCatalog()
        plan.records = self.read(scene)
        plan.maps = self.maps(scene)
        plan.routes = self.routes(scene)
        plan.available_cues = self.saved_cues(scene)

    def remember(self, scene: Scene, plan):
        for event in (plan.metrics or {}).get('gauge_events', ()):
            drive = plan.proposed[event['policy']]
            self.record(scene, drive)
            if getattr(plan, 'attempt', None):
                from .learning.cue_memory import EntryExample
                width, height = plan.attempt.episode.size
                entries = plan.attempt.strategy.entry_examples
                item = EntryExample(width=width, height=height, drive=drive,
                                    source=f'attempt-{plan.attempt.strategy.number+1}')
                entries[:] = [item, *(old for old in entries if
                              (old.width, old.height, old.drive) != (width, height, drive))]
        if plan.learned_icons:
            self.save_icons(scene, plan.icons)
        if plan.reserve_changed:
            self.save_cues(scene, plan.reserved_cues)
