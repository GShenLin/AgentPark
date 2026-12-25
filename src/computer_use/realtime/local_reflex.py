"""Fast (<0.5ms) 60Hz local pixel detector for combat warning flashes and HUD bar thresholds."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .contracts import LocalReflex, TimedAction


@dataclass
class ReflexHit:
    control: str
    hold_ms: int
    score: float
    trigger: str
    delay_ms: int = 0
    pause_actions_ms: int = 0
    followup: tuple[TimedAction, ...] = ()


@dataclass
class _RuleState:
    rule: LocalReflex
    baseline_luma: float | None = None
    armed: bool = False
    cooldown_until: float = 0.0
    below_streak: int = 0
    last_trigger_fill: float | None = None
    stalled_triggers: int = 0


class LocalReflexWatcher:
    """ROI detector operating on BGRA WGC frames for up to 5 concurrent reflex rules."""

    def __init__(self, image_size: tuple[int, int]) -> None:
        self._img_w, self._img_h = image_size
        self._states: list[_RuleState] = []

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

    def evaluate(self, bgra: np.ndarray, now: float) -> ReflexHit | None:
        if not self._states:
            return None
        fh, fw = bgra.shape[:2]
        if fw <= 0 or fh <= 0:
            return None
        sx = fw / max(1, self._img_w)
        sy = fh / max(1, self._img_h)

        for state in self._states:
            if now < state.cooldown_until:
                continue
            rule = state.rule
            x0 = max(0, min(fw - 1, int(rule.region.x * sx)))
            y0 = max(0, min(fh - 1, int(rule.region.y * sy)))
            x1 = max(x0 + 1, min(fw, int((rule.region.x + rule.region.width) * sx)))
            y1 = max(y0 + 1, min(fh, int((rule.region.y + rule.region.height) * sy)))
            sy_step = 2 if (y1 - y0) >= 8 else 1
            sx_step = 2 if (x1 - x0) >= 8 else 1
            roi = bgra[y0:y1:sy_step, x0:x1:sx_step]
            if roi.size == 0:
                continue

            b = roi[:, :, 0].astype(np.int16)
            g = roi[:, :, 1].astype(np.int16)
            r = roi[:, :, 2].astype(np.int16)

            if rule.trigger == 'bar_below':
                # Pure bright white/neutral bar OR vivid crimson/green health bar; avoids yellow bars and grey backgrounds.
                max_c = np.maximum(np.maximum(r, g), b)
                min_c = np.minimum(np.minimum(r, g), b)
                white_bar = (min_c >= 165) & ((max_c - min_c) <= 40)
                red_bar = (r >= 180) & (r - g >= 65) & (r - b >= 65)
                green_bar = (g >= 170) & (g - r >= 50) & (g - b >= 50)
                gold_bar = (r >= 120) & (g >= 88) & (r - b >= 45) & (g - b >= 28)
                col_filled = (white_bar | red_bar | green_bar | gold_bar).mean(axis=0) >= 0.35
                fill = float(col_filled.mean())
                if fill >= 0.90:
                    # Bar restored/refilled (e.g. respawn or manual heal): re-arm resource tracking.
                    state.stalled_triggers = 0
                    state.last_trigger_fill = None
                if 0.008 <= fill < rule.threshold:
                    state.below_streak += 1
                else:
                    state.below_streak = 0
                if state.below_streak >= 6:
                    state.below_streak = 0
                    if state.last_trigger_fill is not None and fill <= state.last_trigger_fill + 0.04:
                        state.stalled_triggers += 1
                    else:
                        state.stalled_triggers = 0
                    if state.stalled_triggers >= 5:
                        # Resource appears depleted (bar did not recover after retries); avoid self-stunning.
                        state.cooldown_until = now + rule.cooldown_ms / 1000.0
                        continue
                    state.last_trigger_fill = fill
                    state.cooldown_until = now + rule.cooldown_ms / 1000.0
                    return ReflexHit(
                        control=rule.control,
                        hold_ms=rule.hold_ms,
                        score=round(fill, 3),
                        trigger=rule.trigger,
                        delay_ms=rule.delay_ms,
                        pause_actions_ms=rule.pause_actions_ms,
                        followup=tuple(rule.followup),
                    )
                continue

            if rule.trigger == 'red_flash':
                mask = (r >= 180) & (r - g >= 70) & (r - b >= 70)
                score = float(mask.mean())
            elif rule.trigger == 'blue_flash':
                # Pure blue/cyan glint (g > r distinguishes cyan/blue parry flashes from purple effects).
                mask = (b >= 170) & (b - r >= 55) & (g >= 110) & (g >= r + 15)
                score = float(mask.mean())
            elif rule.trigger == 'purple_flash':
                # Vivid bright magenta/purple burst (avoids dim ambient purple aura).
                mask = (r >= 170) & (b >= 205) & (b - g >= 45) & (r - g >= 25)
                score = float(mask.mean())
            elif rule.trigger == 'gold_flash':
                mask = (r >= 195) & (g >= 150) & (b <= 115) & (r - b >= 85)
                score = float(mask.mean())
            elif rule.trigger == 'white_flash':
                # Achromatic bright white overlay/prompt (low chroma excludes colored combat sparks/flares).
                max_c = np.maximum(np.maximum(r, g), b)
                min_c = np.minimum(np.minimum(r, g), b)
                chroma = float((max_c - min_c).mean())
                score = float((min_c >= 220).mean()) if chroma <= 11.0 else 0.0
                if score >= rule.threshold:
                    state.cooldown_until = now + rule.cooldown_ms / 1000.0
                    return ReflexHit(
                        control=rule.control,
                        hold_ms=rule.hold_ms,
                        score=round(score, 4),
                        trigger=rule.trigger,
                        delay_ms=rule.delay_ms,
                        pause_actions_ms=rule.pause_actions_ms,
                        followup=tuple(rule.followup),
                    )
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
                state.armed = False
                state.cooldown_until = now + rule.cooldown_ms / 1000.0
                return ReflexHit(
                    control=rule.control,
                    hold_ms=rule.hold_ms,
                    score=round(score, 4),
                    trigger=rule.trigger,
                    delay_ms=rule.delay_ms,
                    pause_actions_ms=rule.pause_actions_ms,
                    followup=tuple(rule.followup),
                )
        return None
