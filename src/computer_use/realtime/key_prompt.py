"""Identify framed single-key prompts in an Actor-selected region, independent of game or locale."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import string

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .visual_pattern import Rectangle

LETTERS = string.ascii_uppercase + string.digits


def vector(glyph):
    img = cv2.resize(glyph, (16, 20), interpolation=cv2.INTER_AREA).astype(np.float32)
    img -= img.mean()
    return img.ravel() / max(float(cv2.norm(img)), 1.)


@lru_cache(maxsize=1)
def alphabet():
    """Rasterize the competing hypotheses once, never on the input writer."""
    faces = [ImageFont.load_default(size=38)]
    import os
    if os.name == 'nt':
        faces.extend(ImageFont.truetype(name, 38) for name in ('arial.ttf', 'arialbd.ttf', 'segoeui.ttf'))
    templates = []
    for letter in LETTERS:
        for font in faces:
            card = Image.new('L', (72, 72))
            ImageDraw.Draw(card).text((4, 4), letter, font=font, fill=255)
            stamp = np.asarray(card.crop(card.getbbox()))
            for threshold in (90, 165):
                templates.append(vector(cv2.threshold(stamp, threshold, 255, cv2.THRESH_BINARY)[1]))
    return np.stack(templates)


@dataclass(frozen=True)
class Watch:
    control: str
    area: Rectangle
    hold_ms: int
    source_frame: int
    measured: bool = False
    controls: tuple[str, ...] = ()

    @property
    def active_controls(self) -> tuple[str, ...]:
        return self.controls if self.controls else (self.control,)

    def choice_key(self) -> tuple:
        """Identity of a watch choice, ignoring only the runtime `measured` marker."""
        return (self.source_frame, self.area, self.hold_ms, self.active_controls)


@dataclass(frozen=True)
class KeyHit:
    watch: Watch
    center: tuple[int, int]
    score: float
    margin: float
    onset: int


def read_cap(gray, box, templates):
    x, y, w, h = box
    border = max(1, round(min(w, h)*.09))
    crop = gray[y+border:y+h-border, x+border:x+w-border]
    if int(crop.max())-int(crop.min()) < 70:
        return None
    _, mask = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY+cv2.THRESH_OTSU)
    if cv2.countNonZero(mask) > mask.size/2:
        mask = cv2.bitwise_not(mask)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        u, v, a, b = cv2.boundingRect(contour)
        if not (.27*h <= b <= .81*h and .1*w <= a <= .78*w and b >= 6):
            continue
        if abs(u+a/2+border-w/2) > w*.14 or abs(v+b/2+border-h/2) > h*.14:
            continue
        scores = np.einsum('ij,j->i', templates, vector(mask[v:v+b, u:u+a]))
        scores = scores.reshape(len(LETTERS), -1).max(axis=1)
        best = int(np.argmax(scores))
        score = float(scores[best])
        margin = score-float(np.partition(scores, -2)[-2])
        if score >= .73 and margin >= .065:
            return LETTERS[best].lower(), score, margin
    return None


def candidates(bgr, watch, *, report_other=None):
    rows, cols = watch.area.slice(bgr.shape)
    crop = bgr[rows, cols]
    if min(crop.shape[:2]) < 11:
        return
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    # Closed contours include both polarities of bordered, circular, diamond, and filled keycaps.
    edges = cv2.Canny(gray, 120, 200, L2gradient=True)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    templates = alphabet()
    wanted = set(watch.active_controls)
    for contour in contours:
        if len(contour) > 160:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if not (11 <= h <= 100 and .65*h <= w <= 1.65*h and cv2.contourArea(contour) >= .48*w*h):
            continue
        result = read_cap(gray, (x, y, w, h), templates)
        if not result:
            continue
        letter, score, margin = result
        center = (cols.start+x+w//2, rows.start+y+h//2)
        if letter in wanted:
            yield letter, center, score, margin, max(w, h)
        elif report_other is not None and score >= .78 and margin >= .085:
            report_other(letter, center, score)


class PromptReader:
    def __init__(self):
        self.identity = self.watch_key = self.previous = None
        self.latched = False
        self.latched_hit: KeyHit | None = None
        self.absent = self.hits = self.scans = self.matches = 0
        self.last_ms = -1
        self.unwatched: dict[str, dict] = {}

    def handover_watch(self, old_watch: Watch, new_watch: Watch | None, *, executed_hit: KeyHit | None = None) -> None:
        """Reconcile scanner state when an active watch is withdrawn or replaced by a new choice."""
        old_key = old_watch.choice_key()
        new_key = new_watch.choice_key() if new_watch is not None else None
        if new_key == old_key:
            return
        if self.watch_key == old_key:
            self.previous = None
        if self.latched and self.latched_hit is not None and executed_hit is not self.latched_hit:
            self.latched = False
            self.latched_hit = None
            self.previous = None
            self.absent = 0

    def release_unissued_hit(self, hit: KeyHit) -> bool:
        """Release the anti-repeat latch when a hit returned by observe() was not queued."""
        if not self.latched or self.latched_hit is not hit:
            return False
        self.latched = False
        self.latched_hit = None
        self.previous = None
        self.absent = 0
        return True

    def stats(self) -> dict:
        out = dict(scans=self.scans, matches=self.matches, hits=self.hits)
        if self.unwatched:
            out['unwatched'] = {k: dict(v) for k, v in self.unwatched.items()}
        return out

    def observe(self, image, watch, sample, epoch):
        identity = (epoch, watch.active_controls) if watch else None
        watch_key = watch.choice_key() if watch else None
        if identity != self.identity:
            self.identity, self.watch_key, self.previous = identity, watch_key, None
            self.latched, self.latched_hit, self.absent = False, None, 0
        elif watch_key != self.watch_key:
            self.watch_key, self.previous = watch_key, None
        if not watch or epoch.is_set():
            return None
        if sample.ms-self.last_ms > 150:
            self.previous = None
        self.last_ms = sample.ms
        self.scans += 1

        def note_other(letter, center, score):
            row = self.unwatched.get(letter)
            if row is None:
                self.unwatched[letter] = dict(count=1, last_frame=sample.frame, center=center, score=round(score, 3))
            else:
                row['count'] += 1
                row['last_frame'] = sample.frame
                row['center'] = center
                row['score'] = max(row['score'], round(score, 3))

        result = max(candidates(image, watch, report_other=note_other), key=lambda item: item[2], default=None)
        if not result:
            self.previous = None
            self.absent += 1
            if self.absent >= 4:
                self.latched = False
                self.latched_hit = None
            return None
        self.matches += 1
        letter, center, score, margin, side = result
        self.absent = 0
        previous = self.previous
        self.previous = letter, center, sample.frame
        if self.latched or previous is None or previous[2] == sample.frame or previous[0] != letter:
            return None
        if max(abs(a-b) for a, b in zip(previous[1], center)) > side:
            return None
        self.latched = True
        self.hits += 1
        matched_watch = watch if letter == watch.control else Watch(
            letter, watch.area, watch.hold_ms, watch.source_frame, watch.measured, watch.controls
        )
        hit = KeyHit(matched_watch, center, round(score, 4), round(margin, 4), previous[2])
        self.latched_hit = hit
        return hit
