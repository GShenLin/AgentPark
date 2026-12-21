"""Objective marker sightings. No path, control, heading or progress is inferred from a HUD icon."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
from typing import Literal

import cv2
import numpy as np
from pydantic import Field

from ...realtime.policy import Contract
from ...realtime.visual_pattern import Rectangle


class RangeLabel(Contract):
    digits: str = Field(pattern=r'^[0-9]{1,7}(\.[0-9]{1,3})?$')
    unit: str | None = Field(min_length=1, max_length=16)


class Waypoint(Contract):
    icon: str = Field(min_length=1, max_length=52)
    symbol: Rectangle
    arrow: Literal['left', 'right', 'up', 'down'] | None
    distance: RangeLabel | None
    same_as: int | None = Field(ge=1, description='Prior waypoint observation ID for the same destination, else null.')


INSTRUCTIONS = (
    'For waypoint use a distinct active destination icon over the live 3D scene on AFTER only. '
    'Exclude map, banner, menu, loot, ability, interaction and enemy markers. Null if absent or ambiguous. '
    'Name its appearance. Give a tight box in thousandths of the AFTER viewport around the icon alone, '
    'excluding adjacent arrow and text. '
    'Report arrow only for an explicit direction arrow, never based on icon position. '
    'Distance requires clearly legible digits attached to this icon indicating distance. Use null if hidden. '
    'Use the visible unit or null for a unitless number. Never copy a number from another frame. '
    'If prior_waypoint refers to this same destination, set same_as to its observed_at, otherwise null. '
)


def _gray(data: str) -> np.ndarray:
    buf = np.frombuffer(base64.b64decode(data, validate=True), np.uint8)
    image = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError('Unreadable waypoint observation.')
    return image


def _peak(gray, template):
    h, w = template.shape
    scores = cv2.matchTemplate(gray, template, cv2.TM_CCOEFF_NORMED)
    _, value, _, (x, y) = cv2.minMaxLoc(scores)
    # Exclude only overlapping placements of the very same detection.
    scores[max(0, y-h+1):y+h, max(0, x-w+1):x+w] = -1.
    runner_up = cv2.minMaxLoc(scores)[1]
    return value, runner_up, ((x+w*.5)/gray.shape[1], (y+h*.5)/gray.shape[0])


@dataclass(frozen=True, eq=False)
class Locator:
    source: int
    template: np.ndarray
    shape: tuple[int, int]
    threshold: float | None = None

    @classmethod
    def learn(cls, image, reading, index):
        sy, sx = reading.symbol.slice(image.shape)
        patch = image[sy, sx]
        if min(patch.shape) < 5 or patch.std() == 0:
            return None
        return cls(index, patch.copy(), image.shape)

    def validate(self, gray, reading):
        """Separate one independently labeled positive from all nonoverlapping placements."""
        if gray.shape != self.shape:
            return None
        value, other, center = _peak(gray, self.template)
        if not reading.symbol.contains(*center) or value <= max(other, 0.):
            return None
        threshold = (value+max(other, 0.))/2.
        return Locator(self.source, self.template, self.shape, threshold)

    def locate(self, image: str, index: int):
        if self.threshold is None:
            return None
        gray = _gray(image)
        if gray.shape != self.shape:
            return None
        value, other, (x, y) = _peak(gray, self.template)
        if not other < self.threshold <= value:
            return None
        return dict(view=index, xy_thousandths=[round(x*1000), round(y*1000)], similarity=round(value, 3),
                    exemplar=self.source)


class WaypointHistory:
    """One chain per destination. Anonymous or stale references start a new chain."""
    def __init__(self):
        self.trail: deque[dict] = deque(maxlen=8)
        self.last_distance = None
        self.locator: Locator | None = None
        self.last_view = None

    def observe(self, event, reading: Waypoint | None, image: str | None):
        index = self.last_view = event['after']
        if reading is None:
            return
        linked = bool(self.trail and reading.same_as == self.trail[-1]['observed_at'])
        if not linked:
            self.trail.clear()
            self.locator = self.last_distance = None
        if image is not None:
            gray = _gray(image)
            if self.locator and self.locator.threshold is None:
                self.locator = self.locator.validate(gray, reading)
            if self.locator is None:
                self.locator = Locator.learn(gray, reading, index)
        rect = reading.symbol
        item = dict(observed_at=index, icon=reading.icon, arrow=reading.arrow, place=event['place'],
                    x_thousandths=(rect.left+rect.right)//2,
                    attribution=event.get('attribution', 'agent' if event.get('controls') else 'unknown'))
        if reading.distance is not None:
            distance = reading.distance
            item['distance'] = distance.model_dump()
            if self.last_distance is not None:
                prior, prior_value = self.last_distance
                if prior_value.unit == distance.unit:
                    item['compared_to'] = prior
                    item['delta'] = round(float(distance.digits)-float(prior_value.digits), 3)
            self.last_distance = index, distance
        self.trail.append(item)

    def context(self):
        if not self.trail:
            return None
        return dict(last_review=self.last_view, visible_at_last_review=self.trail[-1]['observed_at'] == self.last_view,
                    readings=list(self.trail))

    def reference(self):
        if self.trail:
            item = self.trail[-1]
            return dict(observed_at=item['observed_at'], icon=item['icon'])
        return None
