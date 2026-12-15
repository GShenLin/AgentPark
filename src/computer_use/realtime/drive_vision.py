"""Bind an actor's crop-local target to the exact frame it saw. Match locally on fresh frames."""
from __future__ import annotations

from threading import Lock

import cv2

from ..contracts import ComputerUseError
from .drive import DriveMatch
from .vision import AnchorDetector


class DriveDetector(AnchorDetector):
    def __init__(self, observation, scope):
        super().__init__(observation, scope.anchor)
        self.area = scope.area
        self.threshold = scope.threshold
        self.lock = Lock()
        self.reference = (0, None)
        self.maps[self.area] = self._mapping(self.area, (observation.rect[2]-observation.rect[0],
                                                        observation.rect[3]-observation.rect[1]))
        self.scale = min(1., 640/self.area.width)

    def _gray(self, pixels):
        crop = self._sample(pixels, self.area)
        gray = cv2.cvtColor(crop, cv2.COLOR_BGRA2GRAY)
        if self.scale < 1:
            gray = cv2.resize(gray, None, fx=self.scale, fy=self.scale, interpolation=cv2.INTER_AREA)
        return gray

    def prepare(self, frame, drive):
        if drive.view == 'search':
            # A slow search decision must not erase a known feature just as it re-enters view.
            with self.lock:
                return self.reference[1]
        target = drive.target
        if target is None:
            return None
        gray = self._gray(frame.pixels)
        x, y = round(target.x*self.scale), round(target.y*self.scale)
        patch = gray[y:round((target.y+target.height)*self.scale),
                     x:round((target.x+target.width)*self.scale)].copy()
        if patch.std() < 8:
            raise ComputerUseError('Target lacks visual contrast. Choose a distinctive feature.')
        return patch

    def publish(self, generation, patch):
        with self.lock:
            self.reference = generation, patch

    def detect(self, pixels):
        with self.lock:
            generation, patch = self.reference
        anchor, roi = super().detect(pixels)
        offset = None
        if patch is not None and anchor.score >= self.threshold:
            gray = self._gray(pixels)
            response = cv2.matchTemplate(gray, patch, cv2.TM_CCOEFF_NORMED)
            # Suppress all candidates centered on the fixed HUD before choosing the best one.
            left = (self.anchor.x-self.area.x)*self.scale-patch.shape[1]/2
            top = (self.anchor.y-self.area.y)*self.scale-patch.shape[0]/2
            response[max(0, int(top)):max(0, round(top+self.anchor.height*self.scale)),
                     max(0, int(left)):max(0, round(left+self.anchor.width*self.scale))] = -1
            _, score, _, (x, y) = cv2.minMaxLoc(response)
            cx, cy = x+patch.shape[1]/2, y+patch.shape[0]/2
            if score >= self.threshold and not self.anchor.contains(
                    self.area.x+cx/self.scale, self.area.y+cy/self.scale):
                offset = cx*2/gray.shape[1]-1
        return DriveMatch(anchor.score, anchor.x, anchor.y, anchor.scale, anchor.anchor_score,
                          generation, offset), roi
