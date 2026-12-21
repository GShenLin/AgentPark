"""Actor-selected, viewport-local icon examples and their mutually exclusive responses."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

import cv2
import numpy as np
from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from .action_space import LiveDispatchControl
from .policy import Box, Contract


IconName = Annotated[str, Field(min_length=1, max_length=40, pattern=r'^\S+$')]


class IconSample(Contract):
    name: IconName
    region: Box = Field(description='Tight crop of a distinct symbol in the current frame, up to 128x128.')

    @model_validator(mode='after')
    def bounded(self):
        if max(self.region.width, self.region.height) > 128:
            raise ValueError('An icon example must fit in 128x128.')
        return self


class IconBinding(Contract):
    name: IconName
    control: LiveDispatchControl
    hold_ms: int = Field(default=75, ge=30, le=5000)


class IconWatch(Contract):
    region: Box = Field(description='Search within this part of the viewport. Icons can move.')
    bindings: list[IconBinding] = Field(min_length=1, max_length=8, description=(
        'Match saved example names to controls. One press for a distinct appearance of the best match.'))
    threshold: float = Field(default=.84, ge=.5, le=1)
    margin: float = Field(default=.06, ge=0, le=1, description='Reject ambiguous matches to different controls.')
    confirmations: int = Field(default=2, ge=1, le=60)
    finish_after_ms: int | None = Field(default=None, ge=0, le=10000, description=(
        'If set, end this approach at the match. Press once, wait this long after release '
        'and review the result. Omit to keep watching for subsequent prompts.'))
    release_frames: int = Field(default=3, ge=1, le=120, description='Absent frames before accepting the same prompt again.')

    @model_validator(mode='after')
    def distinct(self):
        if len({b.name for b in self.bindings}) != len(self.bindings):
            raise ValueError('Bind each saved example at most once.')
        return self


class IconCatalog:
    """Never retain a whole screen. No file, URL, serialized patch or game-specific control bindings."""

    def __init__(self):
        self._patches: dict[str, np.ndarray] = {}

    def names(self):
        return list(self._patches)

    def updated(self, samples: list[IconSample], bgr, scale: float):
        result = IconCatalog()
        result._patches.update(self._patches)
        for spec in samples:
            if spec.name in result._patches:
                raise ComputerUseError('Choose a new name for each icon sample.')
            if len(result._patches) >= 16:
                raise ComputerUseError('The current viewport already has 16 saved icon samples.')
            x, y, x1, y1 = _bounds(spec.region, scale, bgr)
            patch = cv2.cvtColor(bgr[y:y1, x:x1], cv2.COLOR_BGR2GRAY)
            if min(patch.shape) < 5 or patch.std() < 8:
                raise ComputerUseError('Icon too small or uniform for visual matching.')
            patch.setflags(write=False)
            result._patches[spec.name] = patch
        return result

    def get(self, name):
        if name not in self._patches:
            raise ComputerUseError('No such icon in the current viewport.')
        return self._patches[name]


def _bounds(region, scale, bgr=None):
    x, y = round(region.x * scale), round(region.y * scale)
    x1, y1 = round((region.x + region.width) * scale), round((region.y + region.height) * scale)
    if bgr is not None and (x1 > bgr.shape[1] or y1 > bgr.shape[0]):
        raise ComputerUseError('Icon outside the viewport.')
    return x, y, x1, y1


@dataclass(frozen=True)
class IconHit:
    index: int
    score: float
    center: tuple[int, int]
    onset: int


class IconDetector:
    """Use correlation to localize, then compare intensities to reject low-contrast lookalikes."""

    def __init__(self, catalog: IconCatalog, watch: IconWatch, scale: float):
        self.catalog, self.watch, self.scale = catalog, watch, scale
        self.region = x, y, x1, y1 = _bounds(watch.region, scale)
        self.patches = [catalog.get(b.name) for b in watch.bindings]
        if any(h > y1-y or w > x1-x for h, w in (p.shape for p in self.patches)):
            raise ComputerUseError('Icon does not fit in the search area.')
        self.candidate = self.latched = None
        self.center = None
        self.absent = self.streak = self.serial = 0
        self.hit = None

    def _best(self, bgr):
        x, y, x1, y1 = self.region
        scan = cv2.cvtColor(bgr[y:y1, x:x1], cv2.COLOR_BGR2GRAY)
        scores = []
        for i, patch in enumerate(self.patches):
            _, score, _, (u, v) = cv2.minMaxLoc(cv2.matchTemplate(scan, patch, cv2.TM_CCOEFF_NORMED))
            h, w = patch.shape
            if score < self.watch.threshold - self.watch.margin:
                continue
            # Contrast-normalized scores alone also match shadows with negligible contrast.
            error = cv2.absdiff(scan[v:v+h, u:u+w], patch).mean() / 255
            scores.append((min(score, 1-error), i, (round((x+u+w/2)/self.scale), round((y+v+h/2)/self.scale))))
        if not scores:
            return None
        best = max(scores)
        control = self.watch.bindings[best[1]].control
        if best[0] < self.watch.threshold or any(
                self.watch.bindings[i].control != control and best[0]-s <= self.watch.margin
                for s, i, _ in scores):
            return None
        return best

    def observe(self, bgr) -> IconHit | None:
        best = self._best(bgr)
        if best is None:
            self.streak = 0
            self.absent += 1
            if self.absent >= self.watch.release_frames:
                self.latched = self.hit = None
            return None
        self.absent = 0
        score, index, center = best
        control = self.watch.bindings[index].control
        h, w = self.patches[index].shape
        # Consecutive detections must refer to the same instance, not distant peaks.
        nearby = (self.center and abs(center[0]-self.center[0])*self.scale <= w/2
                  and abs(center[1]-self.center[1])*self.scale <= h/2)
        self.streak = self.streak + 1 if nearby and self.candidate == control else 1
        self.candidate, self.center = control, center
        if self.streak < self.watch.confirmations:
            return None
        if control != self.latched:
            self.latched = control
            self.serial += 1
            self.hit = IconHit(index, round(float(score), 4), center, self.serial)
        # Persist until the writer sees the edge, even if capture outruns it.
        return self.hit
