"""Game-agnostic local-peak combat flash detector and left-anchored HUD bar validator (<0.5ms)."""
from __future__ import annotations

import numpy as np

_GRID_ROWS = 12
_GRID_COLS = 16


def bar_pixel_mask(roi: np.ndarray) -> np.ndarray:
    """Return boolean mask of HUD-bar-colored pixels (white, red, green, or gold)."""
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    white_bar = (min_c >= 165) & ((max_c - min_c) <= 40)
    red_bar = (r >= 180) & (r - g >= 65) & (r - b >= 65)
    green_bar = (g >= 170) & (g - r >= 50) & (g - b >= 50)
    gold_bar = (r >= 120) & (g >= 88) & (r - b >= 45) & (g - b >= 28)
    return white_bar | red_bar | green_bar | gold_bar


def bar_has_border_contrast(
    bgra: np.ndarray,
    *,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    min_contrast: float = 26.0,
) -> bool:
    """Verify filled bar interior stands out sharply against its immediate top or bottom UI border.

    Real HUD bars sit inside a dark backing/outline strip; bright sunlit rock/sky patches extend
    continuously above and below the thin bar ROI so their HSV-Value contrast stays <= ~17.
    """
    fh, fw = bgra.shape[:2]
    rh = y1 - y0
    if rh <= 0 or rh > 48 or x1 <= x0 or fh < 8:
        return True
    pad = max(2, min(6, rh))
    top_y0, top_y1 = max(0, y0 - pad - 1), max(0, y0 - 1)
    bot_y0, bot_y1 = min(fh, y1 + 1), min(fh, y1 + pad + 1)
    has_top = (top_y1 - top_y0) >= 2
    has_bot = (bot_y1 - bot_y0) >= 2
    if not has_top and not has_bot:
        return True

    roi = bgra[y0:y1, x0:x1]
    col_filled = bar_pixel_mask(roi).mean(axis=0) >= 0.35
    if not bool(col_filled.any()):
        return False

    def _col_val(strip: np.ndarray) -> np.ndarray:
        return strip[:, :, :3].max(axis=2).astype(np.float32).mean(axis=0)

    val_in = float(_col_val(roi)[col_filled].mean())
    borders: list[float] = []
    if has_top:
        borders.append(float(_col_val(bgra[top_y0:top_y1, x0:x1])[col_filled].mean()))
    if has_bot:
        borders.append(float(_col_val(bgra[bot_y0:bot_y1, x0:x1])[col_filled].mean()))
    return (val_in - min(borders)) >= min_contrast


def measure_bar_fill_and_validity(
    roi: np.ndarray,
    *,
    full_bgra: np.ndarray | None = None,
    bounds: tuple[int, int, int, int] | None = None,
) -> tuple[float, bool]:
    """Measure HUD bar fill ratio (0..1) and whether pixels form a genuine left-anchored HUD bar.

    Distinguishes real horizontal HUD bars (contiguous fill starting from the left side with a
    crisp top/bottom UI border) from scattered bright world textures (rocks, stairs, sky).
    """
    if roi.size == 0 or roi.shape[1] < 2:
        return 0.0, False
    col_filled = bar_pixel_mask(roi).mean(axis=0) >= 0.35
    total_cols = int(col_filled.shape[0])
    total_fill = float(col_filled.mean())
    if total_fill < 0.015:
        return total_fill, False
    if total_fill >= 0.85:
        is_valid = True
    else:
        # Measure longest contiguous left-anchored filled run (allowing up to 2-column gaps for dividers/glints).
        left_run = 0
        gap = 0
        started = False
        for idx, filled in enumerate(col_filled):
            if filled:
                if not started and idx > max(2, int(total_cols * 0.08)):
                    break
                started = True
                left_run = idx + 1
                gap = 0
            elif started:
                gap += 1
                if gap > 2:
                    break
        left_fill = left_run / float(total_cols)
        is_valid = left_fill >= 0.03 and (left_fill / max(total_fill, 1e-6)) >= 0.60

    if is_valid and full_bgra is not None and bounds is not None:
        x0, y0, x1, y1 = bounds
        is_valid = bar_has_border_contrast(full_bgra, x0=x0, y0=y0, x1=x1, y1=y1)
    return total_fill, is_valid


def flash_color_mask(roi: np.ndarray, trigger: str) -> np.ndarray:
    """Return boolean pixel mask for a named combat flash trigger."""
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    if trigger == 'red_flash':
        return (r >= 180) & (r - g >= 70) & (r - b >= 70)
    if trigger == 'blue_flash':
        # Catch both saturated blue/cyan arcs and bright cyan-white weapon parry glints.
        saturated = (b >= 165) & (b - r >= 42) & (g >= 110) & (g >= r + 10)
        glint = (b >= 218) & (g >= 195) & (b - r >= 26)
        return saturated | glint
    if trigger == 'purple_flash':
        return (r >= 170) & (b >= 205) & (b - g >= 45) & (r - g >= 25)
    if trigger == 'gold_flash':
        return (r >= 195) & (g >= 150) & (b <= 115) & (r - b >= 85)
    if trigger == 'white_flash':
        max_c = np.maximum(np.maximum(r, g), b)
        min_c = np.minimum(np.minimum(r, g), b)
        if float((max_c - min_c).mean()) > 11.0:
            return np.zeros(r.shape, dtype=bool)
        return min_c >= 220
    return np.zeros(r.shape, dtype=bool)


class GridFlashTracker:
    """Detects both global flashes and sudden localized weapon/eye glints via 8x6 grid EMA subtraction."""

    def __init__(self, rows: int = _GRID_ROWS, cols: int = _GRID_COLS) -> None:
        self._rows = max(2, int(rows))
        self._cols = max(2, int(cols))
        self._ema: np.ndarray | None = None

    def reset(self) -> None:
        self._ema = None

    def score(self, mask: np.ndarray) -> tuple[float, float]:
        """Return (effective_score, global_ratio) combining full-ROI density and local cell surge."""
        global_ratio = float(mask.mean())
        h, w = mask.shape
        if h < self._rows * 2 or w < self._cols * 2:
            return global_ratio, global_ratio

        rh = (h // self._rows) * self._rows
        cw = (w // self._cols) * self._cols
        cropped = mask[:rh, :cw]
        cells = cropped.reshape(self._rows, rh // self._rows, self._cols, cw // self._cols).mean(axis=(1, 3))

        if self._ema is None or self._ema.shape != cells.shape:
            self._ema = cells.astype(np.float32)
            return global_ratio, global_ratio

        diff = np.maximum(0.0, cells - self._ema)
        # Slow rolling baseline absorbs static red strings, fire braziers, and moonlight.
        self._ema = 0.85 * self._ema + 0.15 * cells.astype(np.float32)

        # Evaluate 2x2 overlapping windows so a compact glint straddling a grid seam never loses sensitivity.
        win2x2 = (diff[:-1, :-1] + diff[:-1, 1:] + diff[1:, :-1] + diff[1:, 1:]) * 0.25
        peak_spike = float(max(diff.max(), win2x2.max()))

        # Require a crisp localized surge above rolling background to scale into the standard reflex threshold band.
        local_eff = (peak_spike * 0.60) if peak_spike >= 0.14 else 0.0
        return max(global_ratio, local_eff), global_ratio
