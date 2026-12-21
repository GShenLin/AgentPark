"""Self-driving bridge between mid-fight analysis and the live reflex system.

The analysis engine (signal discovery + IncidentLearner) has NO input authority.
It diagnoses why armed reflex hooks missed or proposes new/tuned ColorCue hooks
from observed evidence. The live Actor remains the sole input authority and can
adopt any validated proposal onto drive.cues in one step via arm_now.
"""
from __future__ import annotations

import json
from typing import Literal

from pydantic import Field

from ...realtime.action_space import ChunkAction
from ...realtime.color_cues import ColorCue
from ...realtime.drive_contracts import Drive
from ...realtime.move_playbook import CounterProposal, MoveCounter
from ...realtime.policy import Box, Contract


class HookProposal(Contract):
    """Structured reflex hook recommendation from mid-fight incident analysis."""

    action: Literal['add', 'tune']
    reason: str = Field(min_length=1, max_length=140)
    replaces_index: int | None = Field(default=None, ge=0)
    hue: int = Field(ge=0, lt=360)
    tolerance: int = Field(default=20, ge=5, le=180)
    min_saturation: int = Field(default=100, ge=0, le=255)
    min_value: int = Field(default=140, ge=0, le=255)
    pattern: Literal['area', 'horizontal', 'vertical', 'left_bar'] = 'area'
    region: Box
    edge: Literal['rise', 'fall', 'below'] = 'rise'
    threshold: float = Field(gt=0.0, lt=1.0)
    window_ms: int = Field(default=120, ge=0, le=2000)
    during_gauge: bool = False
    control: str = Field(min_length=1, max_length=32)
    companion: str | None = None
    hold_ms: int = Field(default=160, ge=40, le=3000)
    cooldown_ms: int = Field(default=900, ge=100, le=10000)
    priority: int = Field(default=10, ge=0, le=50)

    def to_color_cue(self, size: tuple[int, int], controls) -> ColorCue | None:
        """Convert to a validated, viewport-bounded ColorCue if controls are authorized."""
        allowed = set(controls)
        if self.control not in allowed:
            return None
        if self.companion is not None and (self.companion not in allowed or self.companion == self.control):
            return None
        width, height = size
        x = max(0, min(self.region.x, width - 4))
        y = max(0, min(self.region.y, height - 4))
        bw = max(4, min(self.region.width, width - x))
        bh = max(4, min(self.region.height, height - y))
        follow_up = []
        if self.companion:
            follow_up.append(ChunkAction(control=self.companion, at_ms=0, duration_ms=min(self.hold_ms, 120)))
        edge_kwargs = {}
        window_ms = self.window_ms
        if self.edge == 'below':
            if self.pattern != 'left_bar':
                return None
            edge_kwargs['below'] = self.threshold
            window_ms = 0
        elif self.edge == 'fall':
            edge_kwargs['fall'] = self.threshold
        else:
            edge_kwargs['rise'] = self.threshold
        try:
            return ColorCue(
                region=Box(x=x, y=y, width=bw, height=bh),
                hue=self.hue,
                tolerance=self.tolerance,
                min_saturation=self.min_saturation,
                min_value=self.min_value,
                pattern=self.pattern,
                during_gauge=self.during_gauge,
                window_ms=window_ms,
                control=self.control,
                hold_ms=self.hold_ms,
                cooldown_ms=self.cooldown_ms,
                priority=self.priority,
                follow_up=follow_up,
                **edge_kwargs,
            )
        except Exception:
            return None


class DynamicHook:
    """Adapter matching CueExample.for_drive() so proposed hooks reuse arm_now cleanly."""

    def __init__(self, cue: ColorCue, *, reason: str, replaces_index: int | None = None):
        self._cue = cue
        self.reason = reason
        self.replaces_index = replaces_index

    def for_drive(self) -> ColorCue:
        return self._cue

    def summary(self, signal_id: int) -> dict:
        c = self._cue
        edge = 'below' if c.below is not None else 'rise' if c.rise is not None else 'fall'
        thr = c.below if c.below is not None else (c.rise if c.rise is not None else c.fall)
        out = dict(
            signal_id=signal_id,
            reason=self.reason,
            hue=c.hue,
            pattern=c.pattern,
            edge=edge,
            threshold=thr,
            region=[c.region.x, c.region.y, c.region.width, c.region.height],
            during_gauge=c.during_gauge,
            control=c.control,
            hold_ms=c.hold_ms,
            priority=c.priority,
        )
        if c.follow_up:
            out['follow_up'] = [step.control for step in c.follow_up]
        if self.replaces_index is not None:
            out['replaces_index'] = self.replaces_index
        return out


def register_hook_proposals(signals: dict, proposals: list[HookProposal], size: tuple[int, int], controls) -> list[dict]:
    """Register validated mid-fight hook proposals into Attempt.signals for one-step arm_now adoption."""
    added: list[dict] = []
    existing = {item.for_drive().model_dump_json(): sid for sid, item in signals.items()}
    next_id = max(signals.keys(), default=0) + 1
    for prop in proposals[:4]:
        cue = prop.to_color_cue(size, controls)
        if cue is None:
            continue
        cue_key = cue.model_dump_json()
        if cue_key in existing:
            sid = existing[cue_key]
            item = signals[sid]
            if isinstance(item, DynamicHook):
                added.append(item.summary(sid))
            else:
                added.append(DynamicHook(cue, reason=prop.reason, replaces_index=prop.replaces_index).summary(sid))
            continue
        hook = DynamicHook(cue, reason=prop.reason, replaces_index=prop.replaces_index)
        signals[next_id] = hook
        existing[cue_key] = next_id
        added.append(hook.summary(next_id))
        next_id += 1
    return added


def _angular_diff(a: int, b: int) -> int:
    d = abs(int(a) - int(b)) % 360
    return min(d, 360 - d)


def apply_armed_hooks(signals: dict, arm_now: list[int], base_cues: list[ColorCue],
                      drive: Drive, directions, scope) -> Drive:
    """Attach selected archived or proposed hooks, replacing superseded tuned cues cleanly."""
    chosen_items = [signals[i] for i in arm_now]
    chosen_cues = [item.for_drive() for item in chosen_items]
    replaced_indices = {
        item.replaces_index for item in chosen_items
        if isinstance(item, DynamicHook) and item.replaces_index is not None
    }
    merged = list(chosen_cues)
    for idx, old in enumerate(base_cues):
        if idx in replaced_indices:
            continue
        # If a newly adopted DynamicHook tunes the same hue/pattern/control family, supersede old copy.
        if any(
            isinstance(item, DynamicHook)
            and old.pattern == item.for_drive().pattern
            and old.control == item.for_drive().control
            and _angular_diff(old.hue, item.for_drive().hue) <= 25
            for item in chosen_items
        ):
            continue
        if old not in merged:
            merged.append(old)
    updated = Drive.model_validate({**drive.model_dump(), 'cues': merged}, context={'directions': directions})
    updated.authorize(scope)
    return updated


def collect_pending_counters(motor, analyst_counters: list[CounterProposal], controls) -> dict[int, MoveCounter]:
    """Gather validated unverified per-move counter proposals ready for Actor authorization."""
    pending: dict[int, MoveCounter] = {}
    allowed = set(controls)
    known = {m.number: m for m in motor.moves}
    for m in motor.moves:
        if m.counter is not None and not m.counter.authorized and m.counter.controls.issubset(allowed):
            pending[m.number] = m.counter
    for prop in analyst_counters:
        if prop.move_id not in known:
            continue
        counter = prop.to_move_counter(allowed, authorized=False)
        if counter is not None:
            pending[prop.move_id] = counter
    return pending


def format_reflex_diagnostics_prompt(cue_diagnostics, pre_loss_bursts, proposed_hooks,
                                     unwatched_keycaps=None, pending_counters=None,
                                     opener_audit=None) -> str:
    """Format compact, non-prescriptive live self-diagnosis context for the Actor."""
    parts = []
    if opener_audit:
        parts.append(
            '\nOpening skill audit from recent combat (skills pressed in first 6.5s followed by resource '
            'collapse or immediate damage — do NOT blindly recall an opener that casts a failing/harmful '
            'opening skill; strip or replace it until its prerequisite is met): '
            + json.dumps(list(opener_audit), ensure_ascii=False, separators=(',', ':'))
        )
    if cue_diagnostics:
        parts.append(
            '\nLive reflex hook diagnostics (current policy; inspect gated_gauge/gated_requires — if they '
            'dominate frames, remove or relax the broken gate — inspect noisy_spam/preempted_others — if a '
            'hook fires excessively or starves defense/heal hooks, raise its threshold, narrow its region, or '
            'shorten its response — plus peak_delta vs threshold and near_misses to tune drive.cues mid-fight): '
            + json.dumps(list(cue_diagnostics), ensure_ascii=False, separators=(',', ':'))
        )
    if unwatched_keycaps:
        parts.append(
            '\nLocally detected framed keycaps in the combat region not currently watched by QTE interaction '
            '(verify in the image; if an on-enemy QTE prompt appears, ensure that key is watched/used): '
            + json.dumps(unwatched_keycaps, ensure_ascii=False, separators=(',', ':'))
        )
    if pre_loss_bursts:
        parts.append(
            '\nAuto-discovered visual color bursts right before recent unblocked losses (game-agnostic HSV scan; '
            'armed_match=null means no armed hook monitored that burst, otherwise diagnosis shows why it missed; '
            'verify against the scene before adding or tuning a ColorCue): '
            + json.dumps(list(pre_loss_bursts)[-4:], ensure_ascii=False, separators=(',', ':'))
        )
    if proposed_hooks:
        parts.append(
            '\nMid-fight analysis hook proposals (untrusted recommendations; pass arm_now=[signal_id] to attach '
            'or replace on the reflex system immediately, or customize in drive.cues): '
            + json.dumps(proposed_hooks, ensure_ascii=False, separators=(',', ':'))
        )
    if pending_counters:
        summary = [dict(move_id=mid, **c.model_dump(exclude={'authorized'})) for mid, c in pending_counters.items()]
        parts.append(
            '\nProposed per-move multi-beat counter playbooks (untrusted recommendations; pass '
            'adopt_counters=[move_id] to authorize immediately, or author/edit dedicated single- or multi-beat '
            'counters via move_counters so each recognized move runs its own counter instead of sharing one guard): '
            + json.dumps(summary, ensure_ascii=False, separators=(',', ':'))
        )
    return ''.join(parts)
