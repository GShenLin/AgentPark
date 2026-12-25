"""Fast (<0.5ms) 60Hz local pixel detector for combat flashes, HUD bars, dark arenas, and mode returns."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .contracts import Box, LocalReflex, SubPolicy, TimedAction


@dataclass
class ReflexHit:
    control: str | None
    hold_ms: int
    score: float
    trigger: str
    delay_ms: int = 0
    pause_actions_ms: int = 0
    followup: tuple[TimedAction, ...] = ()
    switch_mode: str | None = None
    name: str = ''


@dataclass
class _RuleState:
    rule: LocalReflex
    baseline_luma: float | None = None
    armed: bool = False
    cooldown_until: float = 0.0
    below_streak: int = 0
    last_trigger_fill: float | None = None
    stalled_triggers: int = 0


def _slice_roi(bgra: np.ndarray, region: Box, sx: float, sy: float, *, max_dim: int = 0) -> np.ndarray:
    fh, fw = bgra.shape[:2]
    x0 = max(0, min(fw - 1, int(region.x * sx)))
    y0 = max(0, min(fh - 1, int(region.y * sy)))
    x1 = max(x0 + 1, min(fw, int((region.x + region.width) * sx)))
    y1 = max(y0 + 1, min(fh, int((region.y + region.height) * sy)))
    w, h = x1 - x0, y1 - y0
    if max_dim > 0:
        sx_step = max(2, w // max_dim) if w >= 8 else 1
        sy_step = max(2, h // max_dim) if h >= 8 else 1
    else:
        sx_step = 2 if w >= 8 else 1
        sy_step = 2 if h >= 8 else 1
    return bgra[y0:y1:sy_step, x0:x1:sx_step]


def _measure_bar_fill(roi: np.ndarray) -> float:
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    white_bar = (min_c >= 165) & ((max_c - min_c) <= 40)
    red_bar = (r >= 180) & (r - g >= 65) & (r - b >= 65)
    green_bar = (g >= 170) & (g - r >= 50) & (g - b >= 50)
    gold_bar = (r >= 120) & (g >= 88) & (r - b >= 45) & (g - b >= 28)
    col_filled = (white_bar | red_bar | green_bar | gold_bar).mean(axis=0) >= 0.35
    return float(col_filled.mean())


def _measure_luma(roi: np.ndarray) -> float:
    b = roi[:, :, 0].astype(np.float32)
    g = roi[:, :, 1].astype(np.float32)
    r = roi[:, :, 2].astype(np.float32)
    return float((0.114 * b + 0.587 * g + 0.299 * r).mean() / 255.0)


class LocalReflexWatcher:
    """ROI detector operating on BGRA WGC frames for up to 8 concurrent reflex rules."""

    def __init__(self, image_size: tuple[int, int]) -> None:
        self._img_w, self._img_h = image_size
        self._states: list[_RuleState] = []
        self._return_clear_since: float | None = None

    def configure(self, rules: LocalReflex | tuple[LocalReflex, ...] | list[LocalReflex] | None) -> None:
        if rules is None:
            new_rules: tuple[LocalReflex, ...] = ()
        elif isinstance(rules, LocalReflex):
            new_rules = (rules,)
        else:
            new_rules = tuple(rules)
        if tuple(s.rule for s in self._states) == new_rules:
            return
        self._states = [_RuleState(rule=r) for r in new_rules]

    def reset_mode_return(self) -> None:
        self._return_clear_since = None

    def check_mode_return(self, sub: SubPolicy, bgra: np.ndarray, now: float, entered_at: float) -> str | None:
        elapsed_ms = (now - entered_at) * 1000.0
        if sub.duration_ms is not None and elapsed_ms >= sub.duration_ms:
            self._return_clear_since = None
            return 'timeout'
        if sub.return_when == 'never' or sub.return_region is None or elapsed_ms < sub.min_duration_ms:
            self._return_clear_since = None
            return None
        fh, fw = bgra.shape[:2]
        if fw <= 0 or fh <= 0:
            return None
        sx = fw / max(1, self._img_w)
        sy = fh / max(1, self._img_h)
        max_dim = 60 if sub.return_when == 'luma_above' else 0
        roi = _slice_roi(bgra, sub.return_region, sx, sy, max_dim=max_dim)
        if roi.size == 0:
            return None
        val = _measure_luma(roi) if sub.return_when == 'luma_above' else _measure_bar_fill(roi)
        if val >= sub.return_threshold:
            if self._return_clear_since is None:
                self._return_clear_since = now
            if (now - self._return_clear_since) * 1000.0 >= sub.return_hold_ms:
                self._return_clear_since = None
                return sub.return_when
        else:
            self._return_clear_since = None
        return None

    def evaluate(
        self,
        bgra: np.ndarray,
        now: float,
        *,
        allowed_names: frozenset[str] | None = None,
        exclude_mode: str | None = None,
    ) -> ReflexHit | None:
        if not self._states:
            return None
        fh, fw = bgra.shape[:2]
        if fw <= 0 or fh <= 0:
            return None
        sx = fw / max(1, self._img_w)
        sy = fh / max(1, self._img_h)

        for state in self._states:
            rule = state.rule
            if exclude_mode and rule.switch_mode == exclude_mode:
                continue
            if allowed_names and rule.name not in allowed_names and rule.trigger not in allowed_names:
                continue
            if now < state.cooldown_until:
                continue

            max_dim = 60 if rule.trigger == 'luma_below' else 0
            roi = _slice_roi(bgra, rule.region, sx, sy, max_dim=max_dim)
            if roi.size == 0:
                continue

            if rule.trigger == 'bar_below':
                fill = _measure_bar_fill(roi)
                if fill >= 0.90:
                    state.stalled_triggers = 0
                    state.last_trigger_fill = None
                if 0.008 <= fill < rule.threshold:
                    state.below_streak += 1
                else:
                    state.below_streak = 0
                if state.below_streak >= 6:
                    state.below_streak = 0
                    if not self._gate_ok(rule, bgra, sx, sy):
                        continue
                    if state.last_trigger_fill is not None and fill <= state.last_trigger_fill + 0.04:
                        state.stalled_triggers += 1
                    else:
                        state.stalled_triggers = 0
                    max_stalls = 3 if rule.switch_mode else 5
                    if state.stalled_triggers >= max_stalls:
                        state.cooldown_until = now + rule.cooldown_ms / 1000.0
                        continue
                    state.last_trigger_fill = fill
                    state.cooldown_until = now + rule.cooldown_ms / 1000.0
                    return self._make_hit(rule, round(fill, 3))
                continue

            if rule.trigger == 'luma_below':
                mean_luma = _measure_luma(roi)
                if mean_luma >= rule.threshold * 1.15:
                    state.armed = True
                    state.below_streak = 0
                    continue
                if 0.015 <= mean_luma < rule.threshold:
                    state.below_streak += 1
                else:
                    state.below_streak = 0
                if state.below_streak >= 3:
                    state.below_streak = 0
                    if not self._gate_ok(rule, bgra, sx, sy):
                        continue
                    state.armed = False
                    state.cooldown_until = now + rule.cooldown_ms / 1000.0
                    return self._make_hit(rule, round(mean_luma, 3))
                continue

            b = roi[:, :, 0].astype(np.int16)
            g = roi[:, :, 1].astype(np.int16)
            r = roi[:, :, 2].astype(np.int16)

            if rule.trigger == 'red_flash':
                mask = (r >= 180) & (r - g >= 70) & (r - b >= 70)
                score = float(mask.mean())
            elif rule.trigger == 'blue_flash':
                mask = (b >= 170) & (b - r >= 55) & (g >= 110) & (g >= r + 15)
                score = float(mask.mean())
            elif rule.trigger == 'purple_flash':
                mask = (r >= 170) & (b >= 205) & (b - g >= 45) & (r - g >= 25)
                score = float(mask.mean())
            elif rule.trigger == 'gold_flash':
                mask = (r >= 195) & (g >= 150) & (b <= 115) & (r - b >= 85)
                score = float(mask.mean())
            elif rule.trigger == 'white_flash':
                max_c = np.maximum(np.maximum(r, g), b)
                min_c = np.minimum(np.minimum(r, g), b)
                chroma = float((max_c - min_c).mean())
                score = float((min_c >= 220).mean()) if chroma <= 11.0 else 0.0
                if score >= rule.threshold:
                    if not self._gate_ok(rule, bgra, sx, sy):
                        continue
                    state.cooldown_until = now + rule.cooldown_ms / 1000.0
                    return self._make_hit(rule, round(score, 4))
                continue
            else:
                luma = (0.114 * b + 0.587 * g + 0.299 * r) / 255.0
                mean_luma = float(luma.mean())
                if state.baseline_luma is None:
                    state.baseline_luma = mean_luma
                    continue
                score = max(0.0, mean_luma - state.baseline_luma)
                state.baseline_luma = 0.85 * state.baseline_luma + 0.15 * mean_luma

            if score < rule.threshold * 0.6:
                state.armed = True
                continue

            if state.armed and score >= rule.threshold:
                if not self._gate_ok(rule, bgra, sx, sy):
                    continue
                state.armed = False
                state.cooldown_until = now + rule.cooldown_ms / 1000.0
                return self._make_hit(rule, round(score, 4))
        return None

    def _gate_ok(self, rule: LocalReflex, bgra: np.ndarray, sx: float, sy: float) -> bool:
        if rule.gate_region is None or rule.gate_bar_below is None:
            return True
        gate_roi = _slice_roi(bgra, rule.gate_region, sx, sy)
        if gate_roi.size == 0:
            return False
        return _measure_bar_fill(gate_roi) <= rule.gate_bar_below

    def _make_hit(self, rule: LocalReflex, score: float) -> ReflexHit:
        return ReflexHit(
            control=rule.control,
            hold_ms=rule.hold_ms,
            score=score,
            trigger=rule.trigger,
            delay_ms=rule.delay_ms,
            pause_actions_ms=rule.pause_actions_ms,
            followup=tuple(rule.followup),
            switch_mode=rule.switch_mode,
            name=rule.name,
        )
