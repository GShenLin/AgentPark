"""Fast (<0.5ms) 60Hz local pixel detector for combat flashes, HUD bars, dark arenas, and mode returns."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .contracts import Box, LocalReflex, SubPolicy, TimedAction
from .flash_detector import GridFlashTracker, flash_color_mask, measure_bar_fill_and_validity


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
    flash_tracker: GridFlashTracker = field(default_factory=GridFlashTracker)


def _roi_bounds(bgra: np.ndarray, region: Box, sx: float, sy: float) -> tuple[int, int, int, int]:
    fh, fw = bgra.shape[:2]
    x0 = max(0, min(fw - 1, int(region.x * sx)))
    y0 = max(0, min(fh - 1, int(region.y * sy)))
    x1 = max(x0 + 1, min(fw, int((region.x + region.width) * sx)))
    y1 = max(y0 + 1, min(fh, int((region.y + region.height) * sy)))
    return x0, y0, x1, y1


def _slice_roi(bgra: np.ndarray, region: Box, sx: float, sy: float, *, max_dim: int = 0) -> np.ndarray:
    x0, y0, x1, y1 = _roi_bounds(bgra, region, sx, sy)
    w, h = x1 - x0, y1 - y0
    if max_dim > 0:
        sx_step = max(2, w // max_dim) if w >= 8 else 1
        sy_step = max(2, h // max_dim) if h >= 8 else 1
    else:
        sx_step = 2 if w >= 8 else 1
        sy_step = 2 if h >= 8 else 1
    return bgra[y0:y1:sy_step, x0:x1:sx_step]


def _measure_bar_fill(roi: np.ndarray) -> float:
    return measure_bar_fill_and_validity(roi)[0]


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
        prev_by_roi: dict[tuple[Any, ...], float] = {
            (s.rule.trigger, s.rule.region.x, s.rule.region.y, s.rule.region.width, s.rule.region.height): s.cooldown_until
            for s in self._states
            if s.cooldown_until > 0.0
        }
        prev_by_mode: dict[tuple[str, str], float] = {
            (s.rule.trigger, str(s.rule.switch_mode)): s.cooldown_until
            for s in self._states
            if s.cooldown_until > 0.0 and s.rule.switch_mode
        }
        next_states: list[_RuleState] = []
        for r in new_rules:
            st = _RuleState(rule=r)
            roi_key = (r.trigger, r.region.x, r.region.y, r.region.width, r.region.height)
            cd = prev_by_roi.get(roi_key, 0.0)
            if r.switch_mode:
                cd = max(cd, prev_by_mode.get((r.trigger, str(r.switch_mode)), 0.0))
            if cd > 0.0:
                st.cooldown_until = cd
            next_states.append(st)
        self._states = next_states

    def on_mode_exit(self, mode_name: str, now: float) -> None:
        """Start post-mode recovery cooldown on bar_below rules targeting mode_name to prevent double triggers."""
        if not mode_name:
            return
        for st in self._states:
            if st.rule.trigger == 'bar_below' and st.rule.switch_mode == mode_name:
                st.below_streak = 0
                st.cooldown_until = max(st.cooldown_until, now + st.rule.cooldown_ms / 1000.0)

    def reset_mode_return(self) -> None:
        self._return_clear_since = None

    def check_mode_return(self, sub: SubPolicy, bgra: np.ndarray, now: float, entered_at: float) -> str | None:
        elapsed_ms = (now - entered_at) * 1000.0
        if sub.duration_ms is not None and elapsed_ms >= sub.duration_ms:
            self._return_clear_since = None
            return 'timeout'
        if sub.return_when == 'actions_done':
            done_ms = max(sub.min_duration_ms, sub.action_chain_ms() + 450)
            if elapsed_ms >= done_ms:
                self._return_clear_since = None
                return 'actions_done'
            return None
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
            if rule.active_when_bar_region is not None:
                act_roi = _slice_roi(bgra, rule.active_when_bar_region, sx, sy)
                act_bounds = _roi_bounds(bgra, rule.active_when_bar_region, sx, sy)
                if act_roi.size == 0 or not measure_bar_fill_and_validity(act_roi, full_bgra=bgra, bounds=act_bounds)[1]:
                    continue

            max_dim = 60 if rule.trigger == 'luma_below' else 0
            roi = _slice_roi(bgra, rule.region, sx, sy, max_dim=max_dim)
            if roi.size == 0:
                continue

            if rule.trigger == 'bar_below':
                bar_bounds = _roi_bounds(bgra, rule.region, sx, sy)
                fill, is_bar = measure_bar_fill_and_validity(roi, full_bgra=bgra, bounds=bar_bounds)
                if fill >= 0.90:
                    state.stalled_triggers = 0
                    state.last_trigger_fill = None
                if is_bar and 0.008 <= fill < rule.threshold:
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

            if rule.trigger in ('red_flash', 'blue_flash', 'purple_flash', 'gold_flash'):
                mask = flash_color_mask(roi, rule.trigger)
                score, _global_ratio = state.flash_tracker.score(mask)
            elif rule.trigger == 'white_flash':
                mask = flash_color_mask(roi, 'white_flash')
                score = float(mask.mean())
                if score >= rule.threshold:
                    if not self._gate_ok(rule, bgra, sx, sy):
                        continue
                    state.cooldown_until = now + rule.cooldown_ms / 1000.0
                    return self._make_hit(rule, round(score, 4))
                continue
            else:
                b = roi[:, :, 0].astype(np.int16)
                g = roi[:, :, 1].astype(np.int16)
                r = roi[:, :, 2].astype(np.int16)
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
