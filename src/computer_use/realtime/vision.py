"""Build fixed templates from the *authorized screenshot*, not a later live frame."""
from __future__ import annotations

import cv2
import numpy as np

from ..contracts import ComputerUseError, Observation
from .cues import Cue
from .policy import Match, Policy


def _template(pixels):
    if pixels.std() < 8:
        raise ComputerUseError('Template lacks contrast; select a distinctive visual cue.')
    return pixels.copy()


class Reference:
    def __init__(self, reference: Observation, boxes):
        self.size = reference.image_width, reference.image_height
        ref = cv2.imdecode(np.frombuffer(reference.reference_image, np.uint8), cv2.IMREAD_GRAYSCALE)
        if ref is None or ref.shape[::-1] != self.size:
            raise ComputerUseError('Invalid screenshot reference.')
        self.pixels = ref
        x, y, right, bottom = reference.rect
        self.maps = {box: self._mapping(box, (right-x, bottom-y)) for box in boxes if box}

    def _mapping(self, box, native):
        if native == self.size:
            return None
        # Preserve the global half-pixel transform when sampling disjoint crops.
        x = (np.arange(box.x, box.x+box.width, dtype=np.float32)+.5)*(native[0]/self.size[0])-.5
        y = (np.arange(box.y, box.y+box.height, dtype=np.float32)+.5)*(native[1]/self.size[1])-.5
        return cv2.convertMaps(*np.meshgrid(x, y), cv2.CV_16SC2)

    def _sample(self, pixels, box):
        transform = self.maps[box]
        if transform is None:
            # History owns the small patch. A view would pin a full WGC frame.
            return box.crop(pixels).copy()
        return cv2.remap(pixels, *transform, interpolation=cv2.INTER_LINEAR)


class AnchorDetector(Reference):
    """Navigation needs just one fixed patch, or HWND-locked live verification when anchor is None."""
    def __init__(self, reference: Observation, anchor):
        self.anchor = anchor
        if anchor is not None:
            anchor.check(reference.image_width, reference.image_height)
            super().__init__(reference, (anchor,))
            self.template = _template(anchor.crop(self.pixels))
        else:
            super().__init__(reference, ())
            self.template = None
        del self.pixels

    def detect(self, pixels):
        box = self.anchor
        if box is None:
            return Match(1., 0, 0, 1., 1.), np.empty((0, 0, 4), np.uint8)
        image = self._sample(pixels, box)
        gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
        score = float(cv2.matchTemplate(gray, self.template, cv2.TM_CCOEFF_NORMED)[0, 0])
        return Match(score, box.x+box.width//2, box.y+box.height//2, 1., score), image


class Detector(Reference):
    def __init__(self, reference: Observation, policy: Policy, *, cue: Cue | None = None):
        policy.validate_image(reference.image_width, reference.image_height)
        super().__init__(reference, (policy.search, policy.anchor))
        self.policy = policy
        self.anchor = _template(policy.anchor.crop(self.pixels)) if policy.anchor else None
        if cue:
            score = cv2.matchTemplate(self.anchor, cue.anchor, cv2.TM_CCOEFF_NORMED)[0, 0]
            if not policy.tuning.threshold <= score <= 1.:
                raise ComputerUseError('Calibrated scene anchor is missing in the current observation.')
            self.anchor = cue.anchor
        self.patch = patch = cue.target if cue else policy.target.crop(self.pixels).copy()
        del self.pixels
        self.templates = [(s, _template(cv2.resize(patch, (round(patch.shape[1]*s), round(patch.shape[0]*s)),
                                                   interpolation=cv2.INTER_AREA))) for s in policy.scales]
        self.fixed_score = self._fixed_match_score() if cue else -1.
        self.check_threshold(policy.tuning.threshold)

    def check_threshold(self, threshold):
        if self.fixed_score >= threshold:
            raise ComputerUseError('The fixed HUD matches this cue inside the activation zone. Narrow the search.')

    def _fixed_match_score(self):
        """A matching icon inside the permanent HUD cannot be evidence of arrival."""
        anchor, zone = self.policy.anchor, self.policy.zone
        best = -1.
        for _, template in self.templates:
            height, width = template.shape
            # Intersect candidate top-left positions with the allowed center zone.
            x = zone.x-anchor.x-width//2
            y = zone.y-anchor.y-height//2
            x0, y0 = max(0, x), max(0, y)
            x1 = min(anchor.width-width+1, x+zone.width)
            y1 = min(anchor.height-height+1, y+zone.height)
            if x1 <= x0 or y1 <= y0:
                continue
            response = cv2.matchTemplate(self.anchor, template, cv2.TM_CCOEFF_NORMED)
            best = max(best, float(response[y0:y1, x0:x1].max()))
        return best

    def detect(self, pixels):
        roi = self.policy.search
        image = self._sample(pixels, roi)
        gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
        anchor_score = None
        if self.anchor is not None:
            live = cv2.cvtColor(self._sample(pixels, self.policy.anchor), cv2.COLOR_BGRA2GRAY)
            anchor_score = float(cv2.matchTemplate(live, self.anchor, cv2.TM_CCOEFF_NORMED)[0, 0])
        best = None
        for scale, template in self.templates:
            _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(gray, template, cv2.TM_CCOEFF_NORMED))
            if best is None or score > best.score:
                best = Match(score, roi.x+x+template.shape[1]//2, roi.y+y+template.shape[0]//2, scale, anchor_score)
        return best, image
