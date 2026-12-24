"""Short, process-local grayscale history for following an in-flight waypoint."""
from collections import deque
from threading import Lock

import cv2


class RouteSamples:
    def __init__(self):
        self._lock = Lock()
        # At 640x360, 22 MiB maximum. Review work never holds this lock.
        self._rows = deque(maxlen=96)

    def observe(self, seq: int, captured: float, bgr) -> None:
        with self._lock:
            if self._rows and captured - self._rows[-1][1] < .08:
                return
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        with self._lock:
            self._rows.append((seq, captured, gray))

    def between(self, start: int, end: int):
        with self._lock:
            return [(at, gray) for seq, at, gray in self._rows if start < seq < end]
