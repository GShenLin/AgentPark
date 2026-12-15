"""Per-session measurements; images are encoded only on explicit read or review."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import asdict, dataclass
import math
import threading
from time import perf_counter

from ..contracts import ComputerUseError
from .policy import Signal


def distribution(values):
    values = sorted(values)
    if not values:
        return {'count': 0}
    return dict(count=len(values), p50=round(values[math.ceil(.5*len(values))-1], 3),
                p95=round(values[math.ceil(.95*len(values))-1], 3), max=round(values[-1], 3))


@dataclass(frozen=True)
class Evidence:
    signal: Signal
    at_ms: int
    roi: object

    def image(self):
        import cv2
        ok, data = cv2.imencode('.jpg', self.roi, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise ComputerUseError('Could not encode evidence.')
        return base64.b64encode(data).decode('ascii')

    def screenshot(self, index, hwnd):
        return dict(id=f'reflex-{self.signal.seq}', historical=True, image_order=index,
                    window={'id': hwnd}, seq=self.signal.seq, at_ms=self.at_ms,
                    controls=self.signal.controls, mime_type='image/jpeg', base64_image=self.image())


class Feedback:
    def __init__(self):
        self.lock = threading.Lock()
        self.history = deque()
        self.size = 0
        self.total = 0
        self.latest = None
        self.ages = deque(maxlen=7200)
        self.controls = deque(maxlen=100)
        self.first = None
        self.last = None

    def append(self, signal: Signal, roi, origin):
        elapsed = round((signal.arrived-origin)*1000)
        with self.lock:
            self.total += 1
            self.first = self.first or signal.arrived
            self.last = signal.arrived
            self.latest = dict(seq=signal.seq, at_ms=elapsed, revision=signal.revision, streak=signal.streak,
                               match=asdict(signal.match), controls=signal.controls)
            self.ages.append((perf_counter()-signal.arrived)*1000)
            self.controls.extend(e for e in signal.controls['events'] if e['source']=='player')
            if (self.history and elapsed-self.history[-1].at_ms < 125 and signal.streak != 1
                    and not any(e['control'] != 'mouse_move' for e in signal.controls['events'])):
                return
            self.history.append(Evidence(signal, elapsed, roi))
            self.size += roi.nbytes
            while self.size > 24*1024**2 or elapsed-self.history[0].at_ms > 8000:
                self.size -= self.history.popleft().roi.nbytes

    def samples(self, limit):
        with self.lock:
            frames = list(self.history)
        if limit <= 1 or len(frames) <= limit:
            return frames[-limit:] if limit else []
        edges = [x for x in frames[:-1] if any(e['source']=='agent' or e['control']!='mouse_move'
                                               for e in x.signal.controls['events'])]
        chosen = edges[-(limit-1):]
        for item in reversed(frames[:-1]):
            if len(chosen) >= limit-1:
                break
            if item not in chosen:
                chosen.append(item)
        return sorted(chosen, key=lambda x: x.signal.seq) + frames[-1:]

    def stats(self):
        with self.lock:
            ages = list(self.ages)
            span = self.last-self.first if self.total else 0
            data = dict(evaluated=self.total, latest=self.latest, retained=len(self.history),
                        player_events=list(self.controls)[-16:],
                        evaluated_fps=round((self.total-1)/span, 2) if span else None)
        return dict(**data, arrival_to_decision_ms=distribution(ages))
