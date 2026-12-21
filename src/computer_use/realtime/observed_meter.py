"""Read a calibrated HUD feature, using an independent contrast signature to reject missing UI."""
from __future__ import annotations

import cv2
import numpy as np
from pydantic import Field, model_validator

from .policy import Contract
from .resource_signal import GaugeSample
from .visual_pattern import Rectangle


class Palette(Contract):
    hue: int | None = Field(ge=0, lt=360)
    value: int = Field(ge=0, le=255)
    saturation: int = Field(ge=0, le=255)

    def select(self, hsv):
        bright = hsv[..., 2] >= self.value
        if self.hue is None:
            return bright & (hsv[..., 1] <= self.saturation)
        delta = np.abs(hsv[..., 0].astype(np.int16)*2-self.hue)
        return bright & (hsv[..., 1] >= self.saturation) & (np.minimum(delta, 360-delta) <= 32)


def descriptor(patch):
    intensity = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) if patch.ndim == 3 else patch
    # Represent edges, not the reference image. A flat field cannot match a symbol.
    small = cv2.resize(intensity, (6, 6), interpolation=cv2.INTER_AREA).astype(np.float32)
    gradient = np.concatenate([np.diff(small, axis=0).ravel(), np.diff(small, axis=1).ravel()])
    norm = np.linalg.norm(gradient)
    return gradient/max(1., norm), float(norm)


class Symbol(Contract):
    box: Rectangle
    gradient: list[float] = Field(min_length=60, max_length=60)
    contrast: float = Field(gt=0.)
    similarity: float = Field(gt=0., le=1.)

    def visible(self, bgr) -> bool:
        patch = bgr[self.box.slice(bgr.shape)]
        # A tint can saturate one channel while the UI remains visible in the other two.
        # Require independent channel agreement for a displaced luminance signature.
        def matches(image):
            vector, strength = descriptor(image)
            return strength >= self.contrast and float(vector @ self.gradient) >= self.similarity
        return matches(patch) or sum(matches(channel) for channel in cv2.split(patch)) >= 2


class Meter(Contract):
    name: str = Field(min_length=1, max_length=48)
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    marker: Symbol
    box: Rectangle
    palette: Palette
    min_loss: float = Field(default=.06, gt=0., lt=1.)

    @model_validator(mode='after')
    def independent(self):
        a, b = self.marker.box, self.box
        if max(a.left, b.left) < min(a.right, b.right) and max(a.top, b.top) < min(a.bottom, b.bottom):
            raise ValueError('The fill and independent marker must be disjoint.')
        for box in (a, b):
            ys, xs = box.slice((self.height, self.width))
            if ys.stop <= ys.start or xs.stop <= xs.start:
                raise ValueError('A meter feature is too small for this resolution.')
        return self

    def check(self, size):
        if abs(self.width*size[1]/size[0]-self.height) > .5:
            raise ValueError('Calibrated meter aspect ratio changed.')

    def inspect(self, bgr, size) -> GaugeSample:
        if bgr.shape[:2] != (self.height, self.width):
            raise ValueError('Calibrated meter resolution changed.')
        if not self.marker.visible(bgr):
            return GaugeSample(None)
        patch = bgr[self.box.slice(bgr.shape)]
        mask = self.palette.select(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV))
        lengths = np.logical_and.accumulate(mask, axis=1).sum(axis=1)
        fill = lengths.max()
        # A left-filled bar cannot have substantially more lit pixels than its prefix.
        # Overlay flashes can split a visible bar into islands, including several frames in a row.
        if mask.sum(axis=1).max()-fill > max(2, self.min_loss*mask.shape[1]):
            return GaugeSample(None, obscured=True)
        return GaugeSample(round(float(fill/mask.shape[1]), 4))
