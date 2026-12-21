"""Scene-scoped visual examples for recovering previously verified passages. No device actions."""
from __future__ import annotations

import base64
from collections import OrderedDict, deque
from dataclasses import dataclass

import cv2
import numpy as np

from ...contracts import ComputerUseError


@dataclass(frozen=True)
class PassageView:
    place: str
    observation: str
    credited: bool
    departure: bytes
    arrival: bytes
    attribution: str


def thumbnail(data: bytes):
    frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ComputerUseError('Invalid crossing image.')
    height, width = frame.shape[:2]
    factor = min(1., 384/max(width, height))
    if factor != 1:
        frame = cv2.resize(frame, (max(1, round(factor*width)), max(1, round(factor*height))),
                           interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 84])
    if not ok:
        raise ComputerUseError('Cannot encode passage evidence.')
    return buf.tobytes()


class CrossingAtlas:
    """Only retained for the same live scene, authorization, application and active skill."""

    def __init__(self):
        self.views: deque[PassageView] = deque(maxlen=12)
        self.returns: OrderedDict[str, PassageView] = OrderedDict()

    def observe(self, progress, pictures: dict[int, bytes]):
        for row in progress.get('history', []):
            if (row['effect'] != 'crossed' or not row['live']
                    or not (row['credited'] or row.get('observed_passage'))):
                continue
            first, last = (pictures.get(row[k]) for k in ('before', 'after'))
            if not first or not last or first == last:
                continue
            observation = row['milestone'] if row['credited'] else row['evidence']
            sample = PassageView(row['place'], observation, row['credited'], thumbnail(first), thumbnail(last),
                                 row.get('attribution', 'unknown'))
            if row['credited']:
                if sample not in self.views:
                    self.views.append(sample)
            else:
                self.returns[sample.place] = sample
                self.returns.move_to_end(sample.place)
                if len(self.returns) > 3:
                    self.returns.popitem(last=False)

    def images(self):
        items = []
        history = (list(self.views)+list(self.returns.values()))[-self.views.maxlen:]
        for i, example in enumerate(history, 1):
            kind = 'Past crossing' if example.credited else 'Earlier traversal, no progress credit'
            for when, data in (('BEFORE', example.departure), ('AFTER', example.arrival)):
                label = (f'{kind} {i} {when} (untrusted, {example.attribution}): '
                         f'{example.observation} [{example.place}]')
                items.append((label, 'image/jpeg', base64.b64encode(data).decode('ascii')))
        return items
