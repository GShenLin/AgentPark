"""Task-level on-screen facts shared by the verifier, navigator and actor, never an instruction channel."""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from threading import Lock
from typing import Literal

from pydantic import Field

from ...realtime.policy import Contract
from .approaches import Approaches
from .passage_history import PassageHistory
from .waypoint import Waypoint, WaypointHistory


class TrackedObjective(Contract):
    title: str = Field(min_length=1, max_length=80)
    step: str = Field(min_length=1, max_length=140)
    marker: str = Field(min_length=1, max_length=80, description='Visible indication that this is actively tracked.')


class Landmark(Contract):
    """Literal, current location shown on screen. Does not imply completion or saving."""
    name: str = Field(min_length=1, max_length=80)
    kind: Literal['current_location', 'area_entry', 'checkpoint']
    indicator: str = Field(min_length=1, max_length=100)


class Availability(Contract):
    subject: str = Field(min_length=1, max_length=72)
    state: Literal['offered', 'selected', 'active', 'unavailable']
    indicator: str = Field(min_length=1, max_length=100)


_PANEL_HINTS = (
    '背包', '物品', '装备', '菜单', '面板', '界面', '状态', '属性', '护腕', '商店', '制作', '图鉴',
    'inventory', 'backpack', 'bag', 'menu', 'panel', 'equipment', 'gear', 'loadout', 'status',
)


def _is_panel_inspection(place: str, evidence: str) -> bool:
    blob = f'{place} {evidence}'.lower()
    return any(hint in blob for hint in _PANEL_HINTS)


@dataclass(frozen=True)
class Evidence:
    revision: int
    target: TrackedObjective | None
    source: int | None
    outcomes: tuple[dict, ...]
    branches: tuple[dict, ...] = ()
    demonstrations: tuple[dict, ...] = ()
    markers: tuple[Landmark, ...] = ()
    last_marker_view: int | None = None
    traversals: tuple[dict, ...] = ()
    shared_examples: tuple[dict, ...] = ()
    availability: tuple[dict, ...] = ()
    approaches: tuple[dict, ...] = ()
    waypoint: dict | None = None
    path: dict | None = None
    inspected_panels: tuple[dict, ...] = ()

    def marker_context(self):
        if not self.markers:
            return None
        return dict(latest=self.markers[-1].model_dump(), observed_at=self.last_marker_view,
                    historical=self.last_marker_view is None, earlier=[m.name for m in self.markers[:-1]])

    def target_context(self):
        if self.target is None:
            return None
        return dict(**self.target.model_dump(), observed_at=self.source,
                    historical=self.source is None)


class MissionEvidence:
    """A fresh task display outlives camera motion and old guidance, without granting progress credit."""

    def __init__(self, previous: TrackedObjective | None, markers=()):
        self._target = previous
        self._source = None
        self._revision = 0
        self._markers = deque(markers, maxlen=12)
        self._last_marker_view = None
        self._traversals = deque(maxlen=8)
        self._path = PassageHistory()
        self._examples: OrderedDict[str, dict] = OrderedDict()
        self._availability: OrderedDict[str, dict] = OrderedDict()
        self._inspected_panels: OrderedDict[str, dict] = OrderedDict()
        self._approaches = Approaches()
        self._waypoints = WaypointHistory()
        self._results = deque(maxlen=12)
        self._branches: OrderedDict[tuple, dict] = OrderedDict()
        self._demonstrations = deque(maxlen=5)
        self._lock = Lock()

    def waypoint_reference(self):
        with self._lock:
            return self._waypoints.reference()

    def locate(self, image, index):
        with self._lock:
            locator = self._waypoints.locator
        return locator.locate(image, index) if locator else None

    def observe(self, index, controls, player_actions, *, assisted):
        with self._lock:
            self._approaches.observe(index, controls, player_actions, assisted=assisted)

    def record(self, event, objective: TrackedObjective | None, landmark: Landmark | None = None,
               availability: Availability | None = None, *, waypoint: Waypoint | None = None,
               viewport: str | None = None):
        with self._lock:
            revision = self._revision
            if objective is not None:
                # Re-reading a label is not a strategy change.
                if (self._target is None or self._source is None
                        or (objective.title, objective.step) != (self._target.title, self._target.step)):
                    self._revision += 1
                self._target, self._source = objective, event['after']
            elif event['credited'] and event['effect'] == 'objective_changed':
                # An obsolete objective must not steer a new stage with an unreadable title.
                self._revision += 1
                self._target = self._source = None
            if revision != self._revision:
                self._branches.clear()
                self._path = PassageHistory()
                self._demonstrations.clear()
                self._examples.clear()
                self._inspected_panels.clear()
                self._approaches.change_objective(event['after'])
                self._waypoints = WaypointHistory()
            elif event['credited'] and event['effect'] in ('verified_action', 'objective_changed'):
                self._inspected_panels.clear()
            self._waypoints.observe(event, waypoint, viewport)
            self._approaches.record(event)
            self._path.observe(event)
            if landmark is not None:
                if not self._markers or landmark.name != self._markers[-1].name:
                    self._markers.append(landmark)
                    self._revision += 1
                else:
                    self._markers[-1] = landmark
                self._last_marker_view = event['after']
            if availability is not None:
                subject = availability.subject
                self._availability[subject] = dict(availability.model_dump(), observed_at=event['after'],
                                                   place=event['place'])
                self._availability.move_to_end(subject)
                if len(self._availability) > 8:
                    self._availability.popitem(last=False)
                if availability.state == 'unavailable':
                    self._inspected_panels.clear()
            if (event.get('effect') == 'maintenance' and not event.get('credited')
                    and not event.get('milestone') and not event.get('limitation')
                    and _is_panel_inspection(str(event.get('place') or ''), str(event.get('evidence') or ''))):
                panel_name = str(event.get('place') or 'menu').strip() or 'menu'
                self._inspected_panels[panel_name.casefold()] = dict(
                    panel=panel_name, checked_at=event['after'],
                    controls=list(event.get('controls') or ()),
                    evidence=str(event.get('evidence') or '')[:120],
                )
                self._inspected_panels.move_to_end(panel_name.casefold())
                if len(self._inspected_panels) > 6:
                    self._inspected_panels.popitem(last=False)
            elif event.get('limitation'):
                self._inspected_panels.clear()
            result = dict(index=event['after'], place=event['place'], effect=event['effect'],
                          evidence=event['evidence'], credited=event['credited'])
            if event.get('goal_progress'):
                result['goal_progress'] = event['goal_progress']
            if event.get('affected_subject'):
                result['affected_subject'] = event['affected_subject']
            if event.get('credit_denied'):
                result['credit_denied'] = event['credit_denied']
            if event.get('limitation'):
                result['limitation'] = event['limitation']
            if event.get('controls'):
                result['actor_controls'] = event['controls']
                result['attribution'] = 'agent'
            if event.get('player_assisted'):
                result['attribution'] = event['attribution']
                actions = event.get('player_actions')
                if actions and (actions['actions'] or actions.get('pointer_motion_ms')):
                    self._demonstrations.append(dict(result, actor=event['controls'],
                        player=[[a['control'], a['duration_ms'], a['held']] for a in actions['actions']],
                        pointer_moved=bool(actions.get('pointer_motion_ms')), incomplete=actions['incomplete']))
                    if (event['credited'] and event['effect'] in ('crossed', 'verified_action')
                            and not actions['incomplete'] and actions['actions']):
                        self._remember_example(event, actions)
            if (event['effect'] == 'crossed' and event.get('live')
                    and (event['credited'] or event.get('observed_passage'))):
                self._traversals.append({key: event[key] for key in ('before', 'after', 'effect', 'credited',
                    'place', 'milestone', 'live', 'evidence')} | dict(attribution=event.get('attribution', 'agent'),
                                                                    observed_passage=True))
            self._results.append(result)
            self._record_branch(event, result)

    def _remember_example(self, event, actions):
        """Successful joint observations live in this attempt only. No binding or executable macro."""
        counts = {}
        for item in actions['actions']:
            key = item['control']
            presses, elapsed = counts.get(key, (0, 0))
            counts[key] = (presses + int(not item['continued']), elapsed + item['duration_ms'])
        key = event['milestone']
        self._examples[key] = dict(observed=event['after'], visible=event['evidence'],
                                   place=event['place'], player=counts, actor=event['controls'],
                                   pointer_moved=bool(actions.get('pointer_motion_ms')))
        self._examples.move_to_end(key)
        if len(self._examples) > 4:
            self._examples.popitem(last=False)

    def _record_branch(self, event, result):
        """Keep reviewed traversals and blocked trials across turns, keyed by verified graph nodes."""
        if 'from_node' not in event or not event['place']:
            return
        if event['effect'] not in ('obstructed', 'crossed', 'unchanged') and not event.get('revisit'):
            return
        if not event.get('controls') and not event.get('player_actions'):
            return
        key = event['from_node'], event['to_node'], event['effect']
        previous = self._branches.pop(key, None)
        self._branches[key] = dict(result, origin=key[0], destination=key[1],
                                   revisited=bool(event.get('revisit')),
                                   observations=1 + (previous['observations'] if previous else 0))
        if len(self._branches) > 18:
            self._branches.popitem(last=False)

    def snapshot(self) -> Evidence:
        with self._lock:
            return Evidence(self._revision, self._target, self._source, tuple(self._results),
                            tuple(self._branches.values()), tuple(self._demonstrations),
                            tuple(self._markers), self._last_marker_view, tuple(self._traversals),
                            tuple(self._examples.values()), tuple(self._availability.values()),
                            tuple(self._approaches.confirmed), self._waypoints.context(), self._path.context(),
                            tuple(self._inspected_panels.values()))
