"""Exact HWND WGC producer. Never retain a view into a returned GPU mapping."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import threading
from time import perf_counter
from typing import Generic, TypeVar

from ..contracts import ComputerUseError

T = TypeVar('T')
MAX_FRAME_AGE = .080  # seconds, from compositor through the final dispatch check


class Latest(Generic[T]):
    """One unread item. Consumer must never process a growing FIFO."""
    def __init__(self):
        self._ready = threading.Condition()
        self._item: T | None = None
        self.replaced = 0

    def put(self, item: T):
        with self._ready:
            self.replaced += int(self._item is not None)
            self._item = item
            self._ready.notify()

    def take(self, timeout: float) -> T | None:
        with self._ready:
            if self._item is None:
                self._ready.wait(timeout)
            item, self._item = self._item, None
            return item


@dataclass(frozen=True)
class Frame:
    seq: int
    arrived: float
    captured: float
    pixels: object


class WgcStream:
    def __init__(self, window, observation, *, max_frame_age: float = MAX_FRAME_AGE):
        self.hwnd = window['id']
        x, y, right, bottom = observation.rect
        self.size = right-x, bottom-y
        self.max_frame_age = max_frame_age
        self.frames = Latest[Frame]()
        self.total = 0
        self.latest = None
        self.first = None
        self.stamp = 0
        self.stale_frames = 0
        self.max_delay = 0.
        self.max_surface_gap = self.max_delivery_gap = 0.
        self.delivery_gaps = 0

    def _publish(self, frame, arrived: float):
        if (frame.width, frame.height) != self.size:
            raise ComputerUseError('WGC surface size changed or differs from observed bounds.')
        stamp = frame.timespan
        captured = stamp / 10_000_000
        delay = arrived - captured
        if stamp <= 0 or delay < -.05:
            raise ComputerUseError(f'Invalid WGC timestamp (delay {delay*1000:.3f} ms).')
        if stamp <= self.stamp:
            return  # Duplicate or reordered frames cannot confirm a match.
        if self.stamp:
            self.max_surface_gap = max(self.max_surface_gap, (stamp - self.stamp) / 10_000_000)
        self.stamp = stamp
        self.max_delay = max(self.max_delay, delay)
        if delay > self.max_frame_age:
            # A single late callback is not a broken stream. The session's
            # no-fresh-evaluation watchdog still terminates persistent stalls.
            self.stale_frames += 1
            return
        pixels = frame.frame_buffer.copy()
        if self.latest is not None:
            gap = arrived - self.latest
            self.max_delivery_gap = max(self.max_delivery_gap, gap)
            self.delivery_gaps += int(gap > self.max_frame_age)
        self.first = self.first or arrived
        self.latest = arrived
        self.total += 1
        self.frames.put(Frame(self.total, arrived, min(arrived, captured), pixels))

    @contextmanager
    def run(self, token):
        from windows_capture import WindowsCapture
        source = WindowsCapture(window_hwnd=self.hwnd, cursor_capture=False)
        stopping = threading.Event()

        @source.event
        def on_frame_arrived(frame, capture_control):
            arrived = perf_counter()
            if stopping.is_set() or token.is_triggered:
                return
            try:
                self._publish(frame, arrived)
            except Exception as exc:
                token.trigger('capture_error', f'WGC frame rejected: {exc}')

        @source.event
        def on_closed():
            if not stopping.is_set():
                token.trigger('capture_error', 'WGC source closed.')

        control = source.start_free_threaded()
        try:
            yield self
        finally:
            stopping.set()
            control.stop()
            source.frame_handler = source.closed_handler = None

    def stats(self):
        span = self.latest-self.first if self.total else 0
        return dict(captured=self.total, superseded=self.frames.replaced,
                    stale_frames=self.stale_frames, max_capture_delay_ms=round(self.max_delay*1000, 3),
                    max_surface_gap_ms=round(self.max_surface_gap*1000, 3),
                    max_delivery_gap_ms=round(self.max_delivery_gap*1000, 3), delivery_gaps=self.delivery_gaps,
                    capture_fps=round((self.total-1)/span, 2) if span > 0 else None)
