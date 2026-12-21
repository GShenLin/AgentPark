"""Two observed appearances of a state. No user text or device access on the writer path."""
from __future__ import annotations

from collections import deque
import cv2
import numpy as np
from pydantic import Field

from .policy import Contract
from .visual_pattern import Rectangle


def signature(image, box):
    roi = image[box.slice(image.shape)]
    if min(roi.shape[:2]) < 3:
        raise ValueError('The state region is too small to compare.')
    return cv2.resize(roi, (16, 6), interpolation=cv2.INTER_AREA)


class StateCue(Contract):
    box: Rectangle
    active: str = Field(pattern='^[0-9a-f]{576}$')
    clear: str = Field(pattern='^[0-9a-f]{576}$')

    @classmethod
    def learn(cls, box, active, clear):
        a, b = signature(active, box), signature(clear, box)
        if cv2.norm(a, b, cv2.NORM_L2)/np.sqrt(a.size) < 16:
            raise ValueError('State samples do not visibly separate.')
        return cls(box=box, active=a.tobytes().hex(), clear=b.tobytes().hex())

    def anchors(self):
        return [np.frombuffer(bytes.fromhex(x), np.uint8).reshape((6, 16, 3))
                for x in (self.active, self.clear)]

    def read(self, image, anchors):
        a, b = anchors
        roi = signature(image, self.box)
        distance = cv2.norm(a, b)
        da, db = cv2.norm(a, roi), cv2.norm(b, roi)
        if da < distance*.32 and da < db*.55:
            return 'active'
        if db < distance*.32 and db < da*.55:
            return 'clear'
        return 'unknown'


class StateMonitor:
    """Track confirmed entry and release separately. An unknown image cannot prove recovery."""
    def __init__(self):
        self.rules = []
        self.previous = {}
        self.states = {}
        self.transitions = deque(maxlen=80)
        self.segment = None
        self.entries = {}

    def install(self, rules):
        unchanged = {r.number: r.cue for r, _ in self.rules}
        self.rules = [(r, r.cue.anchors()) for r in rules if r.cue]
        keep = {r.number for r, _ in self.rules if unchanged.get(r.number) == r.cue}
        self.states = {k: v for k, v in self.states.items() if k in keep}
        self.previous = {k: v for k, v in self.previous.items() if k in keep}
        self.entries = {}

    def observe(self, image, frame, segment):
        if self.segment != segment:
            self.segment = segment
            self.states.clear()
            self.previous.clear()
        self.entries = {}
        unavailable = set()
        for rule, anchors in self.rules:
            value = rule.cue.read(image, anchors)
            key = rule.number
            previous = self.previous.get(key)
            self.previous[key] = value
            if value != 'unknown' and previous == value and self.states.get(key) != value:
                self.states[key] = value
                if value == 'active' and rule.verified and rule.intent == 'prefer':
                    self.entries[key] = rule.control
                self.transitions.append(dict(frame=frame, rule=key, state=value))
            if (value == 'active' and self.states.get(key) == 'active' and rule.verified
                    and rule.intent == 'avoid'):
                unavailable.add(rule.control)
        return frozenset(unavailable)
