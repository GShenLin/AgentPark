"""Game-agnostic pre-loss visual burst discovery.

Scans recorded frames immediately preceding a discrete loss for sudden localized
chromatic flashes (any hue) so the analysis engine and Actor can self-diagnose
unmonitored visual telegraphs or miscalibrated ColorCue thresholds mid-fight.
"""
from __future__ import annotations

import cv2
import numpy as np

# 18 hue bins of 20 degrees each covering the full 0..360 degree HSV wheel.
_HUE_BINS = 18
_BIN_DEG = 360 // _HUE_BINS
_MIN_SAT = 100
_MIN_VAL = 145
_MAX_WORK_WIDTH = 240


def _angular_diff(a: int, b: int) -> int:
    d = abs(int(a) - int(b)) % 360
    return min(d, 360 - d)


def _decode_hsv(sample, target_w: int) -> tuple[np.ndarray, tuple[int, int]] | None:
    try:
        bgr = sample.decode()
    except Exception:
        return None
    h, w = bgr.shape[:2]
    if w > target_w:
        scale = target_w / float(w)
        bgr = cv2.resize(bgr, (target_w, max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV), (w, h)


def _bin_masks(hsv: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    sat = hsv[..., 1]
    val = hsv[..., 2]
    vivid = (sat >= _MIN_SAT) & (val >= _MIN_VAL)
    # Exclude bottom 16% HUD bar strip so player health/stamina bar animations
    # are not mistaken for world-space attack telegraphs.
    hud_y = int(hsv.shape[0] * 0.84)
    vivid[hud_y:, :] = False
    hue_deg = hsv[..., 0].astype(np.int16) * 2
    # Center bin 0 around 0 deg (-10..+10 deg) so red flashes don't split across 0/360.
    shifted = (hue_deg + _BIN_DEG // 2) % 360
    bins = shifted // _BIN_DEG
    return vivid, bins


def _match_armed_cue(hue: int, box: list[int], diagnostics: tuple[dict, ...] | list[dict]) -> dict | None:
    bx0, by0, bw, bh = box
    bx1, by1 = bx0 + bw, by0 + bh
    best = None
    for row in diagnostics:
        if row.get('pattern') == 'left_bar' or row.get('edge') != 'rise':
            continue
        if _angular_diff(hue, int(row.get('hue', 0))) > 28:
            continue
        rx, ry, rw, rh = row.get('region', [0, 0, 0, 0])
        ix0, iy0 = max(bx0, rx), max(by0, ry)
        ix1, iy1 = min(bx1, rx + rw), min(by1, ry + rh)
        inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
        area = max(1, bw * bh)
        overlap = round(inter / area, 2)
        notes = []
        if row.get('gated_gauge'):
            notes.append(f"gated_gauge={row['gated_gauge']}")
        if row.get('gated_requires'):
            notes.append(f"gated_requires={row['gated_requires']}")
        if overlap < 0.25:
            notes.append('outside_region')
        if row.get('peak_delta', 0.0) < row.get('threshold', 1.0) and not row.get('triggers'):
            notes.append(f"peak_delta={row.get('peak_delta')}<threshold={row.get('threshold')}")
        if row.get('blocked_cooldown'):
            notes.append('cooldown')
        if row.get('blocked_lower_priority'):
            notes.append('lower_priority')
        best = dict(
            cue_index=row['index'],
            overlap=overlap,
            triggers=row.get('triggers', 0),
            diagnosis=','.join(notes) if notes else 'covered',
        )
        break
    return best


def discover_loss_bursts(
    samples,
    loss,
    *,
    viewport_size: tuple[int, int] | None = None,
    cue_diagnostics: tuple[dict, ...] | list[dict] = (),
    lead_range_ms: tuple[int, int] = (40, 1000),
    max_bursts: int = 2,
) -> list[dict]:
    """Find sudden localized vivid color bursts preceding a discrete loss."""
    if loss is None or getattr(loss, 'decline_from', None) is not None:
        return []
    min_lead, max_lead = lead_range_ms
    segment = next((s.segment for s in reversed(samples) if s.frame == loss.frame), None)
    window = [
        s for s in samples
        if (segment is None or s.segment == segment)
        and loss.at_ms - (max_lead + 350) <= s.ms <= loss.at_ms - min_lead
    ]
    if len(window) < 3:
        return []
    # Subsample to at most 14 evenly spaced frames to keep latency < 8ms.
    if len(window) > 14:
        idxs = np.linspace(0, len(window) - 1, 14, dtype=int)
        window = [window[int(i)] for i in idxs]

    decoded = []
    orig_size = viewport_size
    for s in window:
        res = _decode_hsv(s, _MAX_WORK_WIDTH)
        if res is None:
            continue
        hsv, sz = res
        if orig_size is None:
            orig_size = sz
        vivid, bins = _bin_masks(hsv)
        total_px = float(hsv.shape[0] * hsv.shape[1])
        counts = np.bincount(bins[vivid], minlength=_HUE_BINS).astype(np.float32) / max(1.0, total_px)
        decoded.append((s, hsv, vivid, bins, counts))
    if len(decoded) < 3 or orig_size is None:
        return []

    # Baseline is the elementwise minimum over the earliest frames (or running 25th percentile).
    stack = np.stack([item[4] for item in decoded], axis=0)
    baseline = np.percentile(stack, 25, axis=0)
    deltas = stack - baseline[None, :]
    # Focus on frames inside [loss.at_ms - max_lead, loss.at_ms - min_lead].
    candidates = []
    for b in range(_HUE_BINS):
        best_i = -1
        best_d = 0.0
        for i, (s, _, _, _, _) in enumerate(decoded):
            if s.ms < loss.at_ms - max_lead:
                continue
            d = float(deltas[i, b])
            if d > best_d:
                best_d = d
                best_i = i
        if best_i < 0 or best_d < 0.0025:
            continue
        s, hsv, vivid, bins, counts = decoded[best_i]
        mask = vivid & (bins == b)
        ys, xs = np.nonzero(mask)
        if xs.size < 6:
            continue
        # Use 10th..90th percentile box with margin so sparse outliers don't inflate the ROI.
        h_s, w_s = hsv.shape[:2]
        sx = orig_size[0] / float(w_s)
        sy = orig_size[1] / float(h_s)
        x0 = max(0, int(np.percentile(xs, 5) * sx) - 24)
        y0 = max(0, int(np.percentile(ys, 5) * sy) - 24)
        x1 = min(orig_size[0], int(np.percentile(xs, 95) * sx) + 24)
        y1 = min(orig_size[1], int(np.percentile(ys, 95) * sy) + 24)
        bw, bh = max(24, x1 - x0), max(24, y1 - y0)
        # Estimate circular mean hue and robust min_sat / min_val inside mask.
        h_deg = hsv[mask, 0].astype(np.float32) * 2.0
        rad = np.deg2rad(h_deg)
        mean_deg = int(round(np.rad2deg(np.arctan2(np.sin(rad).mean(), np.cos(rad).mean())) % 360))
        sat_p20 = int(np.clip(np.percentile(hsv[mask, 1], 20), 60, 220))
        val_p20 = int(np.clip(np.percentile(hsv[mask, 2], 20), 100, 230))
        # Compute fraction rise relative to this tight box so it maps directly to ColorCue.rise.
        box_area_s = max(1.0, ((bw / sx) * (bh / sy)))
        box_frac = float(xs.size) / box_area_s
        base_s = decoded[max(0, best_i - 2)]
        rx0, ry0 = int(x0 / sx), int(y0 / sy)
        rx1, ry1 = max(rx0 + 1, int(x1 / sx)), max(ry0 + 1, int(y1 / sy))
        base_mask = base_s[2][ry0:ry1, rx0:rx1] & (base_s[3][ry0:ry1, rx0:rx1] == b)
        base_frac = float(base_mask.sum()) / box_area_s
        box_rise = round(max(0.0, box_frac - base_frac), 4)
        if box_rise < 0.002:
            continue
        box = [x0, y0, bw, bh]
        armed = _match_armed_cue(mean_deg, box, cue_diagnostics)
        candidates.append(dict(
            loss_frame=loss.frame,
            frame=s.frame,
            lead_ms=int(loss.at_ms - s.ms),
            hue=mean_deg,
            tolerance=20,
            min_saturation=sat_p20,
            min_value=val_p20,
            region=box,
            rise_delta=box_rise,
            screen_delta=round(best_d, 4),
            armed_match=armed,
        ))
    candidates.sort(key=lambda item: item['screen_delta'], reverse=True)
    return candidates[:max_bursts]
