"""Estimate horizontal sensitivity from repeating views during an actor-requested sweep."""
from __future__ import annotations

from collections import deque
from statistics import median

import cv2
import numpy as np


class Panorama:
    """Collect independent loop closures, measuring mouse counts without assuming a field of view.

    Only same-direction, stationary survey frames belong to the same sweep. A reference must leave
    the field of view (lose positive correlation) and then return. Static scenes give no estimate.
    """

    def __init__(self):
        self.estimate: int | None = None
        self.samples = 0
        self.reset()

    def reset(self):
        self._views = deque(maxlen=512)
        self._counts = deque(maxlen=512)
        self._departed = deque(maxlen=512)
        self._matches = deque(maxlen=64)
        self._direction = 0
        self._last = None

    def observe(self, image: np.ndarray, position: int):
        if position == self._last:
            return
        if self._last is not None:
            direction = 1 if position > self._last else -1
            if self._direction and direction != self._direction:
                self.reset()
            self._direction = direction
        self._last = position
        # Use the distant upper band to exclude most of the avatar and bottom HUD.
        small = cv2.resize(image, (48, 27), interpolation=cv2.INTER_AREA)
        if small.ndim == 3:
            small = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        vector = small[1:12, 4:-4].astype(np.float32).ravel()
        vector -= vector.mean()
        norm = np.linalg.norm(vector)
        if not norm:
            return
        vector /= norm
        if self._views:
            scores = np.einsum('ij,j->i', np.asarray(self._views), vector)
            left = np.asarray(self._departed) | (scores <= 0)
            self._departed = deque(left, maxlen=512)
            matches = np.flatnonzero(left & (scores >= .94))
            if len(matches):
                best = matches[int(np.argmax(scores[matches]))]
                if all(float(v @ vector) < .80 for v, _ in self._matches):
                    self._matches.append((vector, abs(position - self._counts[best])))
                    lengths = [length for _, length in self._matches]
                    if len(lengths) >= 3:
                        center = median(lengths)
                        consistent = [n for n in lengths if abs(n-center) <= .05*center]
                        if len(consistent) >= 3:
                            self.estimate = round(median(consistent))
                            self.samples = len(consistent)
        self._views.append(vector)
        self._counts.append(position)
        self._departed.append(False)
