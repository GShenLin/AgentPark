"""Per-application semantic bindings. No saved visual frames, instructions or action scripts."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import Field

from ...contracts import ComputerUseError
from ...realtime.action_space import LiveControl
from ...realtime.directions import Directions
from ...realtime.policy import Contract
from ..progress import EffectReview, REVIEW
from .archive import write_record
from .mission_evidence import Availability, Landmark, TrackedObjective
from .waypoint import INSTRUCTIONS as WAYPOINT_INSTRUCTIONS, Waypoint

KEY_DISCOVERY = (
    ' Use current_stage as a hypothesis, not a success criterion. In note, prioritize a decisive '
    'correction or missing landmark for that stage. An open_probe is a question only. Report the '
    'discriminating observation if visible. If an abandon condition holds, say why. Do not '
    'repeat a suggestion the actor already tried. Do not give a control or key prescription. '
    'For tracked_objective transcribe the explicitly tracked objective title, current step and tracking '
    'indicator on the AFTER screen. Null unless all three are directly visible. Selected, available, prior, '
    'suggested, completed and inferred objectives do not qualify. Reading an objective is not advancing it. '
    'For current_landmark transcribe a current location explicitly named by an area-entry title, '
    'current-location label or local checkpoint interaction on AFTER. Cite its visible indicator. '
    'Null when inferred, on a destination list, quest text, prior image, or a generic map title. '
    'This is location evidence only, never proof of a save or mission success. '
    'For availability report one explicit, relevant AFTER-screen status for a conditional feature or tool. '
    'Use offered for an equip or unlock question, selected for a preview, active only for an explicit active '
    'or equipped indicator, unavailable for a visible restriction. A tutorial, inventory entry, action request, '
    'prompt dismissal or key press alone does not establish activation. Quote the indicator. Null if absent. '
    'Never treat view occlusion, unverified movement, missing landmarks, ordinary lack of progress, or a terminal state '
    'as availability=unavailable or as a limitation; leave limitation as "" unless an explicit on-screen denial or prerequisite is shown. '
    'Classify the immediate control effect independently from task progress. A clear isolated animation '
    'can establish a gesture even when the objective is unchanged. Do not infer hits, immunity or benefit. '
    'Also report controls learned from THIS observation only. Empty array unless directly supported. '
    'Set requires to the visible name of the necessary tool, mode or ability for a conditional action, '
    'including when displayed in a preview or offer. Use null for general controls. A binding does not establish '
    'which tool is currently active. '
    'label means the visible UI explicitly pairs this key and its action. On a dense controls page '
    'report only the most relevant NEW bindings. A separate reader studies the full page. '
    'An unlabeled button icon alone proves no function. observed requires a single '
    'dispatched control or isolated_player_control in isolation and a clear before/after effect. '
    'Mixed input only supports labels. denied needs visible explicit refusal '
    'of that operation after input. A prompt blinking off with no visible result is not verification. '
    'Use play for in-world controls including opening menus, menu for '
    'controls used inside panels. Never infer from standard layouts, actor claims, guide text or prior labels. '
    'Meaning is a short action name in the user language, evidence a brief literal label or visible result. '
    'Direction identifies avatar locomotion only. Do not repeat known facts without new evidence.'
)


class Finding(Contract):
    control: LiveControl
    context: Literal['play', 'combat', 'menu', 'dialogue', 'vehicle', 'map', 'other']
    gesture: Literal['press', 'hold', 'move']
    meaning: str = Field(min_length=1, max_length=48)
    direction: Literal['forward', 'backward', 'left', 'right'] | None
    basis: Literal['label', 'observed', 'denied']
    evidence: str = Field(min_length=1, max_length=100)
    requires: str | None = Field(default=None, min_length=1, max_length=72)

    @property
    def slot(self):
        return self.context, self.control, self.gesture, self.requires


class Discovery(Finding):
    """A visual reader must distinguish a prerequisite from a general binding explicitly."""
    requires: str | None = Field(min_length=1, max_length=72)


class ControlReview(EffectReview):
    tracked_objective: TrackedObjective | None
    current_landmark: Landmark | None
    availability: Availability | None
    waypoint: Waypoint | None
    bindings: list[Discovery] = Field(max_length=24)


class Page(Contract):
    application: str
    bindings: list[Finding]


def verify_controls(client, **kwargs):
    return client.structured_review('verify_effect', ControlReview, REVIEW+KEY_DISCOVERY+WAYPOINT_INSTRUCTIONS,
                                    'Compare observations and ground any newly visible controls.', **kwargs)


def application_id(window: dict) -> str:
    # Shared player processes can host multiple games. The executable alone is insufficient.
    identity = [window['app'].casefold(), window.get('class_name', ''), window.get('title', '').strip()]
    return sha256(json.dumps(identity, ensure_ascii=False).encode('utf-8')).hexdigest()


def profile_folder(agent):
    from .library import project_root
    return project_root()/'bindings'


class ControlMemory:
    """Admit independently observed evidence and separate conflicting or context-specific meanings."""

    def __init__(self, application: str, folder: Path | None):
        self.application = application
        self.path = folder/f'{application}.json' if folder is not None else None
        self._lock = Lock()
        self.entries: list[Finding] = []
        self.updates: list[dict] = []
        self.denials: list[Finding] = []
        if self.path and self.path.exists():
            page = Page.model_validate_json(self.path.read_bytes())
            if page.application != application:
                raise ComputerUseError('Control memory belongs to a different application.')
            self.entries = page.bindings

    def record(self, pair, findings: list[Finding], *, effect: str):
        demonstrated = pair.demonstrated if pair.player_assisted else None
        controls = {demonstrated} if demonstrated else set(pair.action.controls)
        with self._lock:
            for item in findings:
                reason = None
                if item.basis != 'label' and pair.player_assisted and not demonstrated:
                    reason = 'mixed_player_input'
                elif item.basis == 'observed' and (controls != {item.control}
                        or pair.before.image[2] == pair.after.image[2] or pair.delayed
                        or effect in ('uncertain', 'obstructed')):
                    reason = 'no_isolated_visual_effect'
                elif item.basis == 'denied' and item.control not in controls:
                    reason = 'not_attempted'
                elif item.direction and item.context != 'play':
                    reason = 'not_locomotion'
                elif not item.evidence.strip() or not item.meaning.strip():
                    reason = 'missing_evidence'
                event = dict(item.model_dump(), review=pair.after.index, accepted=not reason, reason=reason)
                if demonstrated and item.basis != 'label':
                    event['source'] = 'player'
                self.updates.append(event)
                if reason:
                    continue
                if item.basis == 'denied':
                    self.denials = [b for b in self.denials if b.slot != item.slot]+[item]
                    continue
                if item.basis == 'observed':
                    self.denials = [b for b in self.denials if b.slot != item.slot]
                # Never silently replace a contradictory observation with an older UI label.
                self.entries = [b for b in self.entries if not (b.slot == item.slot and b.basis == item.basis)]
                self.entries.append(item)

    def add_label(self, frame: int, item: Finding):
        if item.basis != 'label' or (item.direction and item.context != 'play'):
            raise ValueError('Only explicit UI labels can be learned from a still.')
        with self._lock:
            self.entries = [b for b in self.entries if not (b.slot == item.slot and b.basis == item.basis)]
            self.entries.append(item)
            self.updates.append(dict(item.model_dump(), frame=frame, accepted=True, reason=None))

    def directions(self, controls) -> Directions:
        with self._lock:
            candidates = {}
            by_key = {}
            for item in self.entries:
                if item.context == 'play' and item.control in controls and item.requires is None:
                    if item.direction:
                        by_key.setdefault(item.control, set()).add(item.direction)
                        candidates.setdefault(item.direction, set()).add(item.control)
            return Directions(**{name: next(iter(keys)) for name, keys in candidates.items()
                                 if len(keys) == 1 and len(by_key[next(iter(keys))]) == 1})

    def digest(self, controls):
        """Group identical labels without merging gestures, sources or UI contexts."""
        with self._lock:
            labels = {}
            for item in self.entries+self.denials:
                if item.control in controls:
                    key = item.context, item.gesture, item.meaning, item.basis, item.requires
                    labels.setdefault(key, []).append(item.control)
            return [[context, keys, gesture, meaning, basis, requires]
                    for (context, gesture, meaning, basis, requires), keys in labels.items()]

    def context(self, controls):
        with self._lock:
            return [[b.context, b.control, b.gesture, b.meaning, b.basis, b.requires]
                    for b in self.entries+self.denials if b.control in controls]

    def report(self, controls, since: int):
        with self._lock:
            updates = list(self.updates[since:])
        return dict(storage='profile' if self.path else 'skill', application=self.application,
                    available=self.context(controls), updates=updates)

    def save(self):
        if self.path is None:
            return
        with self._lock:
            page = Page(application=self.application, bindings=self.entries)
        write_record(self.path, page)
