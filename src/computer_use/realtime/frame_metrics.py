"""Stateless numpy ROI, camera pan/tilt, and world-translation metrics for FlightRecorder."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .contracts import Box
from .flash_detector import measure_bar_fill_and_validity
from .local_reflex import _measure_luma, _slice_roi


@dataclass(frozen=True)
class RoiMetrics:
    bar_fill: float
    luma: float
    red: float
    blue: float
    purple: float
    white: float
    bar_valid: bool = False

    def to_brief(self) -> dict[str, float]:
        out: dict[str, float] = {'bar': self.bar_fill, 'luma': self.luma}
        if self.red >= 0.005:
            out['red'] = self.red
        if self.blue >= 0.005:
            out['blue'] = self.blue
        if self.purple >= 0.002:
            out['purple'] = self.purple
        if self.white >= 0.05:
            out['white'] = self.white
        return out


@dataclass(frozen=True)
class FlightSample:
    t_sec: float
    arena_luma: float
    motion: float = 0.0
    probes: dict[str, dict[str, float]] = field(default_factory=dict)
    active_mode: str = ''
    mode_switches: tuple[str, ...] = ()
    reflex_log: tuple[str, ...] = ()

    def to_brief(self) -> dict[str, Any]:
        out: dict[str, Any] = {'t': self.t_sec, 'luma': self.arena_luma, 'mot': self.motion}
        if self.active_mode:
            out['mode'] = self.active_mode
        if self.probes:
            out['probes'] = self.probes
        if self.mode_switches:
            out['sw'] = list(self.mode_switches)
        if self.reflex_log:
            out['rfx'] = list(self.reflex_log)
        return out


@dataclass(frozen=True)
class FlightKeyframe:
    t_sec: float
    reason: str
    b64_data: str
    mime_type: str = 'image/jpeg'
    width: int = 0
    height: int = 0


def estimate_pan_and_world_shift(start_thumb: np.ndarray, end_thumb: np.ndarray) -> tuple[float, float]:
    """Estimate horizontal camera pan (% width, +right/-left) and pan-aligned upper-scene translation (0..1)."""
    pan_pct, _tilt_pct, world_shift = estimate_camera_and_world_shift(start_thumb, end_thumb)
    return pan_pct, world_shift


def estimate_pan_shift_pct(start_thumb: np.ndarray, end_thumb: np.ndarray) -> float:
    """Estimate horizontal camera pan (% of screen width, +right / -left) from two grayscale thumbnails."""
    return estimate_camera_and_world_shift(start_thumb, end_thumb)[0]


def downsample_gray(bgra: np.ndarray) -> np.ndarray:
    """Fast 64x36 grayscale thumbnail (~0.04ms) for 5Hz inter-frame motion estimation."""
    fh, fw = bgra.shape[:2]
    sy = max(1, fh // 36)
    sx = max(1, fw // 64)
    small = bgra[::sy, ::sx, :3].astype(np.float32)
    return 0.114 * small[:, :, 0] + 0.587 * small[:, :, 1] + 0.299 * small[:, :, 2]


def _best_1d_lag(p0: np.ndarray, p1: np.ndarray) -> int:
    p0_z = p0 - p0.mean()
    p1_z = p1 - p1.mean()
    if float(np.abs(p0_z).mean()) < 0.6 or float(np.abs(p1_z).mean()) < 0.6:
        return 0
    n = len(p0_z)
    max_lag = n // 2
    best_lag = 0
    best_err = float('inf')
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            err = float(np.abs(p0_z[:n - lag] - p1_z[lag:]).mean())
        else:
            k = -lag
            err = float(np.abs(p0_z[k:] - p1_z[:n - k]).mean())
        if err < best_err:
            best_err = err
            best_lag = lag
    return best_lag


def _best_2d_horizontal_lag(u0: np.ndarray, u1: np.ndarray) -> int:
    """2D upper-band normalized correlation lag (falls back to vertical-invariant 1D profile on pure tilt)."""
    u0_z = u0 - u0.mean()
    u1_z = u1 - u1.mean()
    if float(np.abs(u0_z).mean()) < 0.6 or float(np.abs(u1_z).mean()) < 0.6:
        return 0
    w = u0_z.shape[1]
    max_lag = w // 2
    best_lag = 0
    best_corr = -1.0
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            a, b = u0_z[:, :w - lag], u1_z[:, lag:]
        else:
            k = -lag
            a, b = u0_z[:, k:], u1_z[:, :w - k]
        da = float(a.std())
        db = float(b.std())
        if da < 0.8 or db < 0.8:
            continue
        corr = float(((a / da) * (b / db)).mean())
        if corr > best_corr:
            best_corr = corr
            best_lag = lag
    if best_corr >= 0.25:
        return best_lag
    return _best_1d_lag(u0.mean(axis=0), u1.mean(axis=0))


def estimate_camera_and_world_shift(
    start_thumb: np.ndarray,
    end_thumb: np.ndarray,
) -> tuple[float, float, float]:
    """Estimate (pan_shift_pct +right/-left, tilt_shift_pct +down/-up, pan-aligned world_shift 0..1)."""
    if start_thumb.shape != end_thumb.shape or start_thumb.shape[1] < 16 or start_thumb.shape[0] < 8:
        return 0.0, 0.0, 0.0
    h_pan = max(5, int(start_thumb.shape[0] * 0.45))
    h_cut = max(4, int(start_thumb.shape[0] * 0.6))
    u0 = start_thumb[:h_cut, :]
    u1 = end_thumb[:h_cut, :]
    w = u0.shape[1]
    h = start_thumb.shape[0]

    lag_x = _best_2d_horizontal_lag(start_thumb[:h_pan, :], end_thumb[:h_pan, :])
    # Scene shifts left (lag_x < 0) when camera pans right (+).
    pan_pct = round((-lag_x / float(w)) * 100.0, 1)

    if lag_x >= 0:
        a0, a1 = u0[:, :w - lag_x], u1[:, lag_x:]
        f0, f1 = start_thumb[:, :w - lag_x], end_thumb[:, lag_x:]
    else:
        k = -lag_x
        a0, a1 = u0[:, k:], u1[:, :w - k]
        f0, f1 = start_thumb[:, k:], end_thumb[:, :w - k]

    lag_y = _best_1d_lag(f0.mean(axis=1), f1.mean(axis=1)) if f0.size else 0
    # Scene shifts up (lag_y < 0) when camera tilts down (+).
    tilt_pct = round((-lag_y / float(h)) * 100.0, 1)

    world_shift = round(float(np.abs(a0 - a1).mean()) / 255.0, 4) if a0.size else 0.0
    return pan_pct, tilt_pct, world_shift


def estimate_forward_expansion(start_thumb: np.ndarray, end_thumb: np.ndarray) -> float:
    """Estimate forward camera translation via opposing outward horizontal flow on left vs right halves."""
    if start_thumb.shape != end_thumb.shape or start_thumb.shape[1] < 24 or start_thumb.shape[0] < 12:
        return 0.0
    h, w = start_thumb.shape
    y0, y1 = int(h * 0.25), int(h * 0.80)
    mid = w // 2
    max_lag = max(4, min(mid // 2, int(round(mid * 0.30))))

    def _half_pan(a_raw: np.ndarray, b_raw: np.ndarray) -> tuple[float, float]:
        a = a_raw - a_raw.mean()
        b = b_raw - b_raw.mean()
        hw = a.shape[1]
        best_c, best_lag = -1.0, 0
        for lag in range(-max_lag, max_lag + 1):
            sa, sb = (a[:, :hw - lag], b[:, lag:]) if lag >= 0 else (a[:, -lag:], b[:, :hw + lag])
            da, db = float(sa.std()), float(sb.std())
            if da < 0.8 or db < 0.8:
                continue
            c = float(((sa / da) * (sb / db)).mean())
            if c > best_c:
                best_c, best_lag = c, lag
        return best_c, (-best_lag / float(hw)) * 100.0

    c_l, pan_l = _half_pan(start_thumb[y0:y1, :mid], end_thumb[y0:y1, :mid])
    c_r, pan_r = _half_pan(start_thumb[y0:y1, mid:], end_thumb[y0:y1, mid:])
    if c_l < 0.25 or c_r < 0.25:
        return 0.0
    return round(max(0.0, (pan_l - pan_r) / 200.0), 4)


def probe_roi(bgra: np.ndarray, image_size: tuple[int, int], region: Box) -> RoiMetrics:
    """Measure generic bar fill, luma, and combat-flash color ratios inside a screenshot-space Box."""
    fh, fw = bgra.shape[:2]
    if fw <= 0 or fh <= 0:
        return RoiMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    sx = fw / max(1, image_size[0])
    sy = fh / max(1, image_size[1])
    max_dim = 60 if (region.width >= 300 and region.height >= 200) else 0
    roi = _slice_roi(bgra, region, sx, sy, max_dim=max_dim)
    if roi.size == 0:
        return RoiMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    bx0 = max(0, min(fw - 1, int(region.x * sx)))
    by0 = max(0, min(fh - 1, int(region.y * sy)))
    bx1 = max(bx0 + 1, min(fw, int((region.x + region.width) * sx)))
    by1 = max(by0 + 1, min(fh, int((region.y + region.height) * sy)))
    bar_fill, bar_valid = measure_bar_fill_and_validity(
        roi, full_bgra=bgra if max_dim == 0 else None, bounds=(bx0, by0, bx1, by1)
    )
    luma = _measure_luma(roi)
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    red = float(((r >= 180) & (r - g >= 70) & (r - b >= 70)).mean())
    blue = float(((b >= 170) & (b - r >= 55) & (g >= 110) & (g >= r + 15)).mean())
    purple = float(((r >= 170) & (b >= 205) & (b - g >= 45) & (r - g >= 25)).mean())
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    chroma = float((max_c - min_c).mean())
    white = float((min_c >= 220).mean()) if chroma <= 11.0 else 0.0
    return RoiMetrics(
        bar_fill=round(bar_fill, 3),
        luma=round(luma, 3),
        red=round(red, 4),
        blue=round(blue, 4),
        purple=round(purple, 4),
        white=round(white, 4),
        bar_valid=bar_valid,
    )


def measure_ui_prompt_score(
    bgra: np.ndarray,
    image_size: tuple[int, int],
    region: Box | None = None,
) -> float:
    """Measure crisp HUD keycap/interact-badge edge density (pure UI white/gold next to dark contrast).

    Distinguishes sharp on-screen key prompts (e.g. [E], [Space], [F] badges) from broad bright
    world textures (snow, fog, white paper money) by requiring crisp high-luminance pixels adjacent
    to a dark drop-shadow or badge fill within 1-2 sampled pixels.
    """
    fh, fw = bgra.shape[:2]
    if fw < 16 or fh < 16:
        return 0.0
    if region is not None:
        sx = fw / max(1, image_size[0])
        sy = fh / max(1, image_size[1])
        roi = _slice_roi(bgra, region, sx, sy, max_dim=160)
    else:
        y0, y1 = int(fh * 0.22), int(fh * 0.78)
        x0, x1 = int(fw * 0.24), int(fw * 0.76)
        step_y = max(1, (y1 - y0) // 120)
        step_x = max(1, (x1 - x0) // 160)
        roi = bgra[y0:y1:step_y, x0:x1:step_x]
    if roi.shape[0] < 4 or roi.shape[1] < 4:
        return 0.0

    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    luma = (0.114 * b + 0.587 * g + 0.299 * r)

    # Crisp pure-white keycap strokes or bright UI gold icon glyphs.
    crisp_white = (min_c >= 232) & ((max_c - min_c) <= 22)
    crisp_gold = (r >= 225) & (g >= 185) & (b <= 125) & ((r - b) >= 100)
    glyph = crisp_white | crisp_gold
    if not bool(glyph.any()):
        return 0.0

    # Require immediate dark UI backing/outline in 4-neighborhood (1 or 2 pixels away).
    dark = luma <= 120.0
    h, w = glyph.shape
    core = glyph[2 : h - 2, 2 : w - 2]
    if core.size == 0:
        return 0.0
    near_dark = (
        dark[1 : h - 3, 2 : w - 2]
        | dark[3 : h - 1, 2 : w - 2]
        | dark[2 : h - 2, 1 : w - 3]
        | dark[2 : h - 2, 3 : w - 1]
        | dark[0 : h - 4, 2 : w - 2]
        | dark[4 : h, 2 : w - 2]
        | dark[2 : h - 2, 0 : w - 4]
        | dark[2 : h - 2, 4 : w]
    )
    return round(float((core & near_dark).mean()), 5)
