"""Stateless numpy ROI, camera pan/tilt, and world-translation metrics for FlightRecorder."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .contracts import Box
from .local_reflex import _measure_bar_fill, _measure_luma, _slice_roi


@dataclass(frozen=True)
class RoiMetrics:
    bar_fill: float
    luma: float
    red: float
    blue: float
    purple: float
    white: float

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

    bar_fill = _measure_bar_fill(roi)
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
