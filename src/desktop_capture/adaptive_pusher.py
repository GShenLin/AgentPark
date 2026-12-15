"""Change-driven throttled frame pusher for quasi-realtime voice vision."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from src.computer_use.frame_diff import downscale_luma, mean_abs_diff
from .contracts import CaptureRequest, CapturedFrame

LOGGER = logging.getLogger(__name__)


class AdaptiveFramePusher:
    """Poll desktop display locally and push compressed frames only on meaningful visual changes."""

    def __init__(
        self,
        *,
        grab_frame: Callable[[], tuple[bytes, CapturedFrame]],
        publish_frame: Callable[[CapturedFrame], str],
        is_alive: Callable[[], bool],
        poll_interval_sec: float = 0.5,
        min_push_interval_sec: float = 2.0,
        change_threshold: float = 2.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._grab_frame = grab_frame
        self._publish_frame = publish_frame
        self._is_alive = is_alive
        self.poll_interval_sec = max(0.1, float(poll_interval_sec))
        self.min_push_interval_sec = max(0.5, float(min_push_interval_sec))
        self.change_threshold = max(0.2, float(change_threshold))
        self._clock = clock

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_thumb: bytes | None = None
        self._last_push_at: float = 0.0
        self._pushed_count: int = 0
        self._last_error: str = ''

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    @property
    def pushed_count(self) -> int:
        with self._lock:
            return self._pushed_count

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._wake_event.clear()
            self._last_error = ''
            self._thread = threading.Thread(
                target=self._run, name='voice-adaptive-frame-pusher', daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            self._thread = None

    def trigger_poll_now(self) -> None:
        self._wake_event.set()

    def poll_once(self) -> bool:
        """Evaluate one sample; push iff visual delta exceeds threshold and throttle window elapsed."""
        if self._stop_event.is_set() or not self._is_alive():
            return False
        now = self._clock()
        thumb, frame = self._grab_frame()
        with self._lock:
            prev_thumb = self._last_thumb
            elapsed = now - self._last_push_at
        changed = prev_thumb is None or mean_abs_diff(prev_thumb, thumb) >= self.change_threshold
        if not changed:
            return False
        if prev_thumb is not None and elapsed < self.min_push_interval_sec:
            return False
        self._publish_frame(frame)
        with self._lock:
            self._last_thumb = thumb
            self._last_push_at = self._clock()
            self._pushed_count += 1
            self._last_error = ''
        return True

    def _run(self) -> None:
        while not self._stop_event.is_set() and self._is_alive():
            try:
                self.poll_once()
            except Exception as exc:
                LOGGER.debug('Adaptive frame push skipped: %s', exc)
                with self._lock:
                    self._last_error = str(exc)[:300]
            self._wake_event.wait(timeout=self.poll_interval_sec)
            self._wake_event.clear()


def grab_windows_display_with_luma(display_id: str, max_chars: int = 120_000) -> tuple[bytes, CapturedFrame]:
    """Capture one display and compute its luma fingerprint in a single grab."""
    import base64
    import io
    from PIL import Image
    from .windows import execute_capture

    frame = execute_capture(CaptureRequest(action='frame', display_id=display_id, max_chars=max_chars))
    if not isinstance(frame, CapturedFrame):
        raise RuntimeError('Unexpected capture payload.')
    raw_b64 = frame.image.split(',', 1)[1] if ',' in frame.image else frame.image
    image = Image.open(io.BytesIO(base64.b64decode(raw_b64)))
    return downscale_luma(image), frame
