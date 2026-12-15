"""Small owner-bound local templates. A cue can never substitute for an observation."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from time import perf_counter
from uuid import uuid4

from src.runtime_cancellation import raise_if_cancel_requested
from ..contracts import ComputerUseError, Observation
from .policy import Box, Policy


@dataclass(frozen=True)
class Cue:
    owner: str
    scope: tuple
    created: float
    target_box: Box
    anchor_box: Box
    control: str
    target: object
    anchor: object


def _scope(observation: Observation):
    w = observation.window
    return (w['id'], w['pid'], w['process_started'], w['app'],
            observation.root_id, observation.rect, observation.image_width, observation.image_height,
            observation.options['image_profile'])


class CueBank:
    """16 pairs of <=256x256 single-channel patches, at most 2 MiB per service."""
    def __init__(self, clock=perf_counter):
        self.clock = clock
        self._lock = Lock()
        self._items: OrderedDict[str, Cue] = OrderedDict()

    def _expire(self):
        now = self.clock()
        while self._items and now - next(iter(self._items.values())).created >= 900:
            self._items.popitem(last=False)

    def remember(self, observation, policy, detector, cancel):
        if (not policy.tuning.paused or policy.anchor is None
                or any(max(box.width, box.height) > 256 for box in (policy.target, policy.anchor))):
            raise ComputerUseError('Calibrate paused with a fixed anchor and patches up to 256x256.')
        with self._lock:
            raise_if_cancel_requested(cancel)
            self._expire()
            token = uuid4().hex
            self._items[token] = Cue(observation.owner, _scope(observation), self.clock(), policy.target,
                                     policy.anchor, policy.control, detector.patch.copy(), detector.anchor.copy())
            if len(self._items) > 16:
                self._items.popitem(last=False)
            return token

    def lookup(self, token, observation):
        with self._lock:
            self._expire()
            cue = self._items.get(token)
            if cue is None or cue.owner != observation.owner or cue.scope != _scope(observation):
                raise ComputerUseError('Missing, expired or mismatched cue. Calibrate again.')
            return cue

    def require(self, token, observation, policy: Policy):
        cue = self.lookup(token, observation)
        if (cue.target_box, cue.anchor_box, cue.control) != (policy.target, policy.anchor, policy.control):
            raise ComputerUseError('Calibrated target, anchor or control changed.')
        return cue

    def forget(self, owner):
        with self._lock:
            for key, cue in list(self._items.items()):
                if cue.owner == owner:
                    del self._items[key]
