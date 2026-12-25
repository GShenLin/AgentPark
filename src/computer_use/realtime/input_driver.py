"""Clean 125Hz input driver owning all physical key, mouse, and smooth camera edges."""
from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Callable

from ..contracts import ControlBusy
from .contracts import Box, InputSummary, LivePolicy, ReflexDevice, TimedAction
from .local_reflex import ReflexHit


@dataclass
class _ScheduledHold:
    control: str
    start_at: float
    end_at: float
    pressed: bool = False
    done: bool = False


class InputDriver:
    """Single-thread 125Hz executor for continuous movement, combos, camera pans, and reflexes."""

    def __init__(
        self,
        device: ReflexDevice,
        area: Box,
        allowed_controls: frozenset[str],
        *,
        clock: Callable[[], float] = perf_counter,
    ) -> None:
        self.device = device
        self.area = area
        self.allowed = allowed_controls
        self.clock = clock
        self.device.limit_pointer(area)

        self._policy: LivePolicy | None = None
        self._move_held: set[str] = set()
        self._move_end: float | None = None
        self._action_held: set[str] = set()
        self._opening_queue: list[_ScheduledHold] = []
        self._queue: list[_ScheduledHold] = []
        self._cycle_end: float = 0.0

        # Smooth camera turn state (sub-pixel accumulator).
        self._cam_rem_dx: float = 0.0
        self._cam_rem_dy: float = 0.0
        self._cam_end: float = 0.0
        self._cam_last: float = 0.0
        self._cam_acc_x: float = 0.0
        self._cam_acc_y: float = 0.0

        # Active reflex override holds & optional action pause window (e.g. heal completion).
        self._reflex_holds: list[_ScheduledHold] = []
        self._actions_paused_until: float = 0.0

        # Telemetry accumulated since last harvest().
        self._since = self.clock()
        self._dispatched: list[str] = []
        self._cam_sent_x = 0
        self._cam_sent_y = 0
        self._reflex_triggers = 0
        self._reflex_log: list[str] = []
        self._player_yielded: list[str] = []
        self._focus_waits = 0

    def record_focus_wait(self) -> None:
        self._focus_waits += 1

    def apply_policy(self, policy: LivePolicy) -> None:
        policy.check_controls(self.allowed)
        now = self.clock()
        self._policy = policy

        # 1. Smoothly reconcile movement holds without bouncing unchanged keys.
        target_move = set(policy.move)
        for key in list(self._move_held - target_move):
            self._release(key, from_move=True)
        for key in sorted(target_move - self._move_held):
            self._press(key, for_move=True)
        self._move_end = (now + policy.move_ms / 1000.0) if (target_move and policy.move_ms is not None) else None

        # 2. Replace action timeline cleanly: release any action key not part of move.
        for key in list(self._action_held):
            if key not in self._move_held:
                self._release(key, from_move=False)
            else:
                self._action_held.discard(key)
        self._opening_queue = self._build_holds(policy.opening_actions, now)
        opening_end = max((item.end_at for item in self._opening_queue), default=now)
        action_origin = (opening_end + 0.04) if self._opening_queue else now
        self._schedule_actions(policy.actions, action_origin)

        # 3. Configure smooth camera pan.
        self._cam_rem_dx = float(policy.camera_dx)
        self._cam_rem_dy = float(policy.camera_dy)
        self._cam_acc_x = 0.0
        self._cam_acc_y = 0.0
        self._cam_last = now
        self._cam_end = now + (policy.camera_ms / 1000.0) if (policy.camera_dx or policy.camera_dy) else now

    def trigger_reflex(self, hit: ReflexHit) -> None:
        if hit.control not in self.allowed:
            return
        now = self.clock()
        # Do not interrupt an in-flight priority pause window (e.g. healing animation).
        if now < self._actions_paused_until:
            return
        # End conflicting non-movement action holds immediately (and re-edge delayed parry controls).
        for key in list(self._action_held):
            if (key != hit.control or hit.delay_ms > 0) and key not in self._move_held:
                self._release(key, from_move=False)
        # Honor explicit impact timing delay_ms; for long animation pauses (>=600ms, e.g. heal) with delay_ms=0, wait 140ms.
        delay_ms = hit.delay_ms if hit.delay_ms > 0 else (140 if hit.pause_actions_ms >= 600 else 0)
        delay = delay_ms / 1000.0
        holds = [
            _ScheduledHold(
                control=hit.control,
                start_at=now + delay,
                end_at=now + delay + hit.hold_ms / 1000.0,
            )
        ]
        # For animation-protected priority actions (e.g. healing), queue one retry tap +280ms later
        # inside the same pause window so a press swallowed by swing recovery or hitstun still fires.
        if hit.pause_actions_ms >= 600:
            retry_start = now + delay + 0.28
            holds.append(
                _ScheduledHold(
                    control=hit.control,
                    start_at=retry_start,
                    end_at=retry_start + hit.hold_ms / 1000.0,
                )
            )
        if hit.followup:
            followup_origin = now + delay + hit.hold_ms / 1000.0 + 0.03
            for fa in hit.followup:
                if fa.control in self.allowed:
                    holds.append(
                        _ScheduledHold(
                            control=fa.control,
                            start_at=followup_origin + fa.at_ms / 1000.0,
                            end_at=followup_origin + (fa.at_ms + fa.duration_ms) / 1000.0,
                        )
                    )
        self._reflex_holds = holds
        if hit.pause_actions_ms > 0:
            self._actions_paused_until = max(self._actions_paused_until, now + delay + hit.pause_actions_ms / 1000.0)
        self._reflex_triggers += 1
        self._reflex_log.append(f'{hit.trigger}->{hit.control}({hit.score})')
        self._tick_hold(self._reflex_holds[0], now)

    def tick(self) -> None:
        now = self.clock()
        self.device.check()

        # 0. Release bounded move_ms holds cleanly once elapsed.
        if self._move_end is not None and now >= self._move_end:
            self._move_end = None
            for key in list(self._move_held):
                self._release(key, from_move=True)

        # 1. Maintain reflex holds if active.
        if self._reflex_holds:
            any_alive = False
            for rhold in self._reflex_holds:
                if not rhold.done:
                    self._tick_hold(rhold, now)
                    if not rhold.done:
                        any_alive = True
            if not any_alive:
                self._reflex_holds.clear()
                if self._policy and self._policy.repeat and self._policy.actions and now >= self._actions_paused_until:
                    self._schedule_actions(self._policy.actions, now)

        # 2. Advance one-shot opening actions, then timed/repeating actions.
        actions_paused = bool(self._reflex_holds) or now < self._actions_paused_until
        opening_busy = False
        if self._opening_queue:
            for item in self._opening_queue:
                if not item.done:
                    if not actions_paused or item.pressed:
                        self._tick_hold(item, now)
                    if not item.done:
                        opening_busy = True
            if not opening_busy:
                self._opening_queue.clear()

        if not opening_busy and self._queue:
            all_done = True
            for item in self._queue:
                if not item.done:
                    if not actions_paused or item.pressed:
                        self._tick_hold(item, now)
                    if not item.done:
                        all_done = False
            if all_done and self._policy and self._policy.repeat and self._policy.actions and not actions_paused:
                if now >= self._cycle_end + self._policy.repeat_gap_ms / 1000.0:
                    self._schedule_actions(self._policy.actions, now)

        # 3. Advance smooth camera turn.
        if self._cam_rem_dx or self._cam_rem_dy:
            self._tick_camera(now)

    def release_all(self) -> None:
        """Unconditionally release every physical key/button held by this driver."""
        held = list(self._move_held | self._action_held)
        self._move_held.clear()
        self._move_end = None
        self._action_held.clear()
        self._opening_queue.clear()
        self._queue.clear()
        self._reflex_holds.clear()
        self._cam_rem_dx = 0.0
        self._cam_rem_dy = 0.0
        for control in held:
            try:
                self.device.reflex_edge(control, False)
            except Exception:
                self.device.relinquish_reflex(control)

    def harvest_summary(self) -> InputSummary:
        now = self.clock()
        summary = InputSummary(
            elapsed_ms=round((now - self._since) * 1000),
            held_move=tuple(sorted(self._move_held)),
            dispatched=list(self._dispatched),
            camera_dx_sent=self._cam_sent_x,
            camera_dy_sent=self._cam_sent_y,
            reflex_triggers=self._reflex_triggers,
            reflex_log=list(self._reflex_log),
            player_yielded=list(self._player_yielded),
            focus_waits=self._focus_waits,
        )
        self._since = now
        self._dispatched.clear()
        self._cam_sent_x = 0
        self._cam_sent_y = 0
        self._reflex_triggers = 0
        self._reflex_log.clear()
        self._player_yielded.clear()
        self._focus_waits = 0
        return summary

    def _build_holds(self, actions: list[TimedAction], origin: float) -> list[_ScheduledHold]:
        return [
            _ScheduledHold(
                control=a.control,
                start_at=origin + a.at_ms / 1000.0,
                end_at=origin + (a.at_ms + a.duration_ms) / 1000.0,
            )
            for a in actions
        ]

    def _schedule_actions(self, actions: list[TimedAction], origin: float) -> None:
        self._queue = self._build_holds(actions, origin)
        self._cycle_end = max((item.end_at for item in self._queue), default=origin)

    def _tick_hold(self, item: _ScheduledHold, now: float) -> None:
        if not item.pressed and now >= item.start_at:
            if now >= item.end_at:
                item.done = True
                return
            item.pressed = self._press(item.control, for_move=False)
            if not item.pressed:
                item.done = True
        if item.pressed and now >= item.end_at:
            if item.control not in self._move_held:
                self._release(item.control, from_move=False)
            else:
                self._action_held.discard(item.control)
            item.done = True

    def _tick_camera(self, now: float) -> None:
        dt = max(0.0, now - self._cam_last)
        self._cam_last = now
        remaining = self._cam_end - now
        if remaining <= 0.0:
            step_x = int(round(self._cam_rem_dx + self._cam_acc_x))
            step_y = int(round(self._cam_rem_dy + self._cam_acc_y))
            self._cam_rem_dx = self._cam_rem_dy = 0.0
            self._cam_acc_x = self._cam_acc_y = 0.0
        else:
            frac = min(1.0, dt / max(dt, remaining))
            dx_f = self._cam_rem_dx * frac + self._cam_acc_x
            dy_f = self._cam_rem_dy * frac + self._cam_acc_y
            step_x = int(round(dx_f))
            step_y = int(round(dy_f))
            self._cam_acc_x = dx_f - step_x
            self._cam_acc_y = dy_f - step_y
            self._cam_rem_dx -= dx_f - self._cam_acc_x
            self._cam_rem_dy -= dy_f - self._cam_acc_y
        if step_x or step_y:
            try:
                self.device.relative(step_x, step_y)
                self._cam_sent_x += step_x
                self._cam_sent_y += step_y
            except ControlBusy:
                self._player_yielded.append('move_relative')

    def _press(self, control: str, *, for_move: bool) -> bool:
        if control in self._move_held or control in self._action_held:
            if for_move:
                self._move_held.add(control)
            else:
                self._action_held.add(control)
            return True
        area = self.area if control.startswith('mouse_') else None
        try:
            if not self.device.verify_reflex(control, area, 'none'):
                self._player_yielded.append(control)
                return False
            self.device.reflex_edge(control, True)
        except ControlBusy:
            self._player_yielded.append(control)
            return False
        if for_move:
            self._move_held.add(control)
        else:
            self._action_held.add(control)
        self._dispatched.append(control)
        return True

    def _release(self, control: str, *, from_move: bool) -> None:
        if from_move:
            self._move_held.discard(control)
            if control in self._action_held:
                return
        else:
            self._action_held.discard(control)
            if control in self._move_held:
                return
        try:
            self.device.reflex_edge(control, False)
        except Exception:
            self.device.relinquish_reflex(control)
