"""Bind an actor's crop-local target to the exact frame it saw. Match locally on fresh frames."""
from __future__ import annotations

from threading import Lock

import cv2

from ..contracts import ComputerUseError
from .drive import DriveMatch
from .vision import AnchorDetector


TRACK_SCALES = (0.82, 1.0, 1.22)


class StatusMonitor:
    """Detect persistent changes in a selected fixed HUD patch, without inferring their meaning."""
    def __init__(self):
        self.reference = None
        self.changed = self.revision = 0

    def observe(self, crop):
        # Compare to the last accepted state, so gradual changes also accumulate.
        # Ignore isolated flashes and small differences from rendering noise.
        sample = cv2.resize(crop[:, :, :3], (32, 12), interpolation=cv2.INTER_AREA)
        if self.reference is None:
            self.reference = sample
        delta = cv2.absdiff(self.reference, sample).max(axis=2)
        self.changed = self.changed + 1 if (delta >= 32).mean() >= .08 else 0
        if self.changed >= 2:
            self.revision += 1
            self.changed = 0
            self.reference = sample
        return self.revision


class DriveDetector(AnchorDetector):
    def __init__(self, observation, scope):
        super().__init__(observation, scope.anchor)
        self.area = scope.area
        self.threshold = scope.threshold
        self.track_threshold = min(0.62, max(0.50, scope.threshold - 0.15))
        self.lock = Lock()
        self.reference = (0, None)
        self.maps[self.area] = self._mapping(self.area, (observation.rect[2]-observation.rect[0],
                                                        observation.rect[3]-observation.rect[1]))
        self.scale = min(1., 640/self.area.width)
        self.status = StatusMonitor()
        self.region = scope.status_region
        if self.region:
            self.maps[self.region] = self._mapping(self.region, (observation.rect[2]-observation.rect[0],
                                                                 observation.rect[3]-observation.rect[1]))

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
        patches = []
        ph, pw = patch.shape
        gh, gw = gray.shape
        for scale in TRACK_SCALES:
            if scale == 1.0:
                patches.append(patch)
                continue
            nh, nw = round(ph * scale), round(pw * scale)
            if nh < 8 or nw < 8 or nh > gh or nw > gw:
                continue
            interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
            patches.append(cv2.resize(patch, (nw, nh), interpolation=interp))
        return tuple(patches)

    def publish(self, generation, patch):
        with self.lock:
            self.reference = generation, patch

    def _suppress_anchor(self, response, ph, pw):
        # Suppress candidates whose center falls inside the fixed anchor, safely clipping external anchors.
        left = (self.anchor.x - self.area.x) * self.scale - pw / 2
        top = (self.anchor.y - self.area.y) * self.scale - ph / 2
        right = left + self.anchor.width * self.scale
        bottom = top + self.anchor.height * self.scale
        y0 = max(0, int(top))
        y1 = min(response.shape[0], max(0, round(bottom)))
        x0 = max(0, int(left))
        x1 = min(response.shape[1], max(0, round(right)))
        if y0 < y1 and x0 < x1:
            response[y0:y1, x0:x1] = -1

    def detect(self, pixels):
        with self.lock:
            generation, patches = self.reference
        anchor, roi = super().detect(pixels)
        if self.region and anchor.score >= self.threshold:
            self.status.observe(self._sample(pixels, self.region))
        offset = None
        if patches is not None and anchor.score >= self.threshold:
            gray = self._gray(pixels)
            gh, gw = gray.shape
            best = None
            for patch in patches:
                ph, pw = patch.shape
                if ph > gh or pw > gw:
                    continue
                response = cv2.matchTemplate(gray, patch, cv2.TM_CCOEFF_NORMED)
                self._suppress_anchor(response, ph, pw)
                _, score, _, (x, y) = cv2.minMaxLoc(response)
                if best is None or score > best[0]:
                    best = (score, x + pw / 2, y + ph / 2)
            if best is not None:
                score, cx, cy = best
                if score >= self.track_threshold and not self.anchor.contains(
                        self.area.x + cx / self.scale, self.area.y + cy / self.scale):
                    offset = cx * 2 / gw - 1
        return DriveMatch(anchor.score, anchor.x, anchor.y, anchor.scale, anchor.anchor_score,
                          generation, offset, self.status.revision), roi
