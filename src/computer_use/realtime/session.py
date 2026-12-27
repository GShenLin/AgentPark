"""LiveGameSession: WGC capture + 125Hz InputDriver + 60Hz local reflex + focus safety."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import math
import threading
from time import perf_counter, sleep
from typing import Any, Callable

import numpy as np
from PIL import Image

from src.runtime_cancellation import CancellationRequested, is_cancel_requested
from ..contracts import ComputerUseError, ForegroundLost, Observation
from ..human_guard import HumanInterruptToken
from .capture import Frame, WgcStream
from .contracts import Box, InputSummary, LivePolicy
from .input_driver import InputDriver
from .local_reflex import LocalReflexWatcher

_TICK_SEC = 0.008  # 125 Hz input loop
_MAX_ENCODE_WIDTH = 960
_JPEG_QUALITY = 74


@dataclass(frozen=True)
class CapturedView:
    seq: int
    at_ms: int
    mime_type: str
    b64_data: str
    width: int
    height: int
    input_summary: InputSummary


_DARK_LUMA_MIN = 0.018
_DARK_LUMA_TRIGGER = 0.17
_DARK_LUMA_TARGET = 0.28


def _enhance_dark_rgb_for_vision(rgb: np.ndarray) -> np.ndarray:
    """Apply fast (<0.5ms) adaptive gamma + soft-shoulder highlight lift purely to dark vision-model JPEGs."""
    sample = rgb[::8, ::8]
    if sample.size == 0:
        return rgb
    mean_luma = float(
        (0.299 * sample[:, :, 0] + 0.587 * sample[:, :, 1] + 0.114 * sample[:, :, 2]).mean() / 255.0
    )
    if mean_luma < _DARK_LUMA_MIN or mean_luma >= _DARK_LUMA_TRIGGER:
        return rgb
    gamma = max(0.46, min(0.84, math.log(_DARK_LUMA_TARGET) / math.log(max(mean_luma, 0.03))))
    p98_raw = float(np.percentile(sample, 98))
    p98_lifted = ((p98_raw / 255.0) ** gamma) * 255.0
    scale = 232.0 / max(120.0, p98_lifted) if p98_lifted < 215.0 else 1.0
    scale = min(1.30, max(1.0, scale))
    ramp = np.arange(256, dtype=np.float32) / 255.0
    raw_lifted = (ramp ** gamma) * 255.0 * scale
    # Soft highlight rolloff above 215 prevents whiteout so crisp white UI badges ([Space]/[E]/O) stay legible.
    knee = 215.0
    over = np.maximum(0.0, raw_lifted - knee)
    soft = np.where(raw_lifted > knee, knee + 40.0 * np.tanh(over / 55.0), raw_lifted)
    lifted = np.clip(soft, 0.0, 255.0).astype(np.uint8)
    return lifted[rgb]


def encode_frame_jpeg(
    bgra: Any,
    *,
    max_width: int = _MAX_ENCODE_WIDTH,
    quality: int = _JPEG_QUALITY,
    ruler_hfov_deg: float | None = None,
) -> tuple[str, int, int]:
    """Convert BGRA numpy buffer into a fast RGB JPEG base64 string (auto-lifting very dark scenes for vision)."""
    h, w = bgra.shape[:2]
    # BGRA -> RGB via slice view (no extra cv2 dependency required).
    rgb = bgra[:, :, 2::-1]
    img = Image.fromarray(rgb, mode='RGB')
    if w > max_width:
        scale = max_width / float(w)
        img = img.resize((max_width, max(1, int(round(h * scale)))), Image.Resampling.BILINEAR)
    arr = np.asarray(img)
    enhanced = _enhance_dark_rgb_for_vision(arr)
    if enhanced is not arr:
        img = Image.fromarray(enhanced, mode='RGB')
    if ruler_hfov_deg is not None and ruler_hfov_deg > 0:
        from ..complex_mcp.nav_ruler import draw_vision_ruler_overlay
        img = draw_vision_ruler_overlay(img, hfov_deg=float(ruler_hfov_deg))
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=quality, optimize=False)
    return base64.b64encode(buf.getvalue()).decode('ascii'), img.width, img.height


class LiveGameSession:
    """Single-window real-time gameplay session bridging WGC frames and 125Hz input."""

    def __init__(
        self,
        backend: Any,
        window: dict[str, Any],
        observation: Observation,
        allowed_controls: frozenset[str],
        cancel: Any,
        *,
        pause_token: HumanInterruptToken | None = None,
        on_frame: Callable[[Frame], None] | None = None,
        max_encode_width: int = _MAX_ENCODE_WIDTH,
        jpeg_quality: int = _JPEG_QUALITY,
    ) -> None:
        self.backend = backend
        self.window = dict(window)
        self.observation = observation
        self.allowed_controls = allowed_controls
        self.cancel = cancel
        self.pause_token = pause_token
        self._on_frame = on_frame
        self._max_encode_width = max(320, int(max_encode_width))
        self._jpeg_quality = max(40, min(95, int(jpeg_quality)))
        self._ruler_hfov_deg: float | None = None
        self.area = Box(x=0, y=0, width=observation.image_width, height=observation.image_height)

        self._lock = threading.Lock()
        self._frame_cond = threading.Condition(self._lock)
        self._latest_frame: Frame | None = None
        self._pending_policy: LivePolicy | None = None
        self._has_pending_policy = False
        self._pending_nudge: tuple[int, int, int] | None = None
        self._policy_version = 0
        self._stop = threading.Event()
        self._error: Exception | None = None
        self._origin = perf_counter()
        self._thread: threading.Thread | None = None
        self._driver: InputDriver | None = None
        self._stream: WgcStream | None = None
        w, h = observation.image_width, observation.image_height
        if w > self._max_encode_width:
            scale = self._max_encode_width / float(w)
            enc_size = (self._max_encode_width, max(1, int(round(h * scale))))
        else:
            enc_size = (w, h)
        self._reflex = LocalReflexWatcher(enc_size)
        self.focus_paused = False

    def __enter__(self) -> LiveGameSession:
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start(self) -> None:
        device = self.backend.reflex_device(self.window, self.observation)
        self._driver = InputDriver(device, self.area, self.allowed_controls)
        self._stream = WgcStream(self.window, self.observation, max_frame_age=0.25)
        self._origin = perf_counter()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name='cu-live-session', daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._frame_cond:
            self._frame_cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def set_ruler_hfov_deg(self, hfov_deg: float | None) -> None:
        self._ruler_hfov_deg = float(hfov_deg) if (hfov_deg is not None and hfov_deg > 0) else None

    def latest_frame(self) -> Frame | None:
        with self._lock:
            return self._latest_frame

    def apply_policy(self, policy: LivePolicy) -> int:
        policy.check_controls(self.allowed_controls)
        with self._lock:
            self._check_error_unlocked()
            self._pending_policy = policy
            self._has_pending_policy = True
            self._policy_version += 1
            if not policy.keep_reflexes:
                self._reflex.configure(policy.all_reflexes())
            self._reflex.reset_mode_return()
            return self._policy_version

    def nudge_camera(self, dx: int, dy: int = 0, camera_ms: int = 90) -> None:
        """Queue a non-disruptive relative camera trim on the 125Hz input thread."""
        if dx == 0 and dy == 0:
            return
        with self._lock:
            self._check_error_unlocked()
            self._pending_nudge = (int(dx), int(dy), max(40, min(400, int(camera_ms))))

    def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
        deadline = perf_counter() + timeout_sec
        with self._frame_cond:
            while not self._stop.is_set() and not is_cancel_requested(self.cancel):
                self._check_error_unlocked()
                if self._latest_frame is not None and self._latest_frame.seq > after_seq and not self.focus_paused:
                    frame = self._latest_frame
                    summary = self._driver.harvest_summary() if self._driver else InputSummary()
                    break
                remaining = deadline - perf_counter()
                if remaining <= 0:
                    if self._latest_frame is not None and not self.focus_paused:
                        frame = self._latest_frame
                        summary = self._driver.harvest_summary() if self._driver else InputSummary()
                        break
                    raise ComputerUseError('Timed out waiting for a live game frame (check window focus).')
                self._frame_cond.wait(timeout=min(0.05, remaining))
            else:
                self._check_error_unlocked()
                raise CancellationRequested('Live game session stopped.')

        b64, width, height = encode_frame_jpeg(
            frame.pixels,
            max_width=self._max_encode_width,
            quality=self._jpeg_quality,
            ruler_hfov_deg=self._ruler_hfov_deg,
        )
        at_ms = max(0, round((frame.captured - self._origin) * 1000))
        return CapturedView(
            seq=frame.seq,
            at_ms=at_ms,
            mime_type='image/jpeg',
            b64_data=b64,
            width=width,
            height=height,
            input_summary=summary,
        )

    def _check_error_unlocked(self) -> None:
        if self._error is not None:
            raise self._error

    def _run_loop(self) -> None:
        driver = self._driver
        stream = self._stream
        assert driver is not None and stream is not None
        capture_token = HumanInterruptToken()
        try:
            with stream.run(capture_token):
                while not self._stop.is_set() and not is_cancel_requested(self.cancel):
                    if capture_token.is_triggered:
                        raise ComputerUseError(capture_token.detail or 'WGC capture stopped.')

                    # 1. Drain latest WGC frame (non-blocking) and run 60Hz mode-return + local reflex check.
                    frame = stream.frames.take(timeout=0.0)
                    if frame is not None:
                        with self._frame_cond:
                            self._latest_frame = frame
                            self._frame_cond.notify_all()
                        if self._on_frame is not None:
                            try:
                                self._on_frame(frame)
                            except Exception:
                                pass
                        if not self.focus_paused:
                            now_rfx = perf_counter()
                            try:
                                if driver.active_mode is not None:
                                    reason = self._reflex.check_mode_return(
                                        driver.active_mode,
                                        frame.pixels,
                                        now_rfx,
                                        driver.active_mode_since,
                                    )
                                    if reason is not None:
                                        exited_name = driver.active_mode_name
                                        driver.exit_mode(reason)
                                        self._reflex.on_mode_exit(exited_name, now_rfx)
                                        self._reflex.reset_mode_return()
                                cur_mode = driver.active_mode
                                allowed_names = frozenset(cur_mode.allow_reflexes) if (cur_mode and cur_mode.allow_reflexes) else None
                                exclude_mode = driver.active_mode_name or None
                                hit = self._reflex.evaluate(
                                    frame.pixels,
                                    now_rfx,
                                    allowed_names=allowed_names,
                                    exclude_mode=exclude_mode,
                                )
                                if hit is not None:
                                    if hit.switch_mode and hit.switch_mode in driver.base_modes:
                                        target_sub = driver.base_modes[hit.switch_mode]
                                        if cur_mode is None or target_sub.priority >= cur_mode.priority:
                                            driver.enter_mode(hit.switch_mode, target_sub, hit)
                                            self._reflex.reset_mode_return()
                                    else:
                                        driver.trigger_reflex(hit)
                            except ForegroundLost:
                                self._enter_focus_wait(driver)

                    # 2. Respect explicit user pause.
                    if self.pause_token is not None and self.pause_token.is_paused:
                        driver.release_all()
                        sleep(0.02)
                        continue

                    # 3. If paused due to focus loss, wait silently until target HWND returns.
                    if self.focus_paused:
                        if self._try_resume_focus(driver):
                            self.focus_paused = False
                        else:
                            sleep(0.04)
                            continue

                    # 4. Apply any newly published policy or camera nudge atomically on the driver thread.
                    policy_to_apply: LivePolicy | None = None
                    nudge_to_apply: tuple[int, int, int] | None = None
                    with self._lock:
                        if self._has_pending_policy:
                            policy_to_apply = self._pending_policy
                            self._has_pending_policy = False
                            self._pending_nudge = None
                        elif self._pending_nudge is not None:
                            nudge_to_apply = self._pending_nudge
                            self._pending_nudge = None
                    try:
                        if policy_to_apply is not None:
                            driver.apply_policy(policy_to_apply)
                        elif nudge_to_apply is not None:
                            driver.nudge_camera(*nudge_to_apply)
                        driver.tick()
                    except ForegroundLost:
                        self._enter_focus_wait(driver)
                        continue

                    sleep(_TICK_SEC)
        except Exception as exc:
            if not is_cancel_requested(self.cancel) and not self._stop.is_set():
                with self._frame_cond:
                    self._error = exc
                    self._frame_cond.notify_all()
        finally:
            driver.release_all()
            self._stop.set()
            with self._frame_cond:
                self._frame_cond.notify_all()

    def _enter_focus_wait(self, driver: InputDriver) -> None:
        driver.release_all()
        if not self.focus_paused:
            self.focus_paused = True
            driver.record_focus_wait()

    def _try_resume_focus(self, driver: InputDriver) -> bool:
        try:
            driver.device.check()
            return True
        except ForegroundLost:
            return False
        except Exception:
            return False
