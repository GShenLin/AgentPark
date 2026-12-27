"""Clean 125Hz input driver owning all physical key, mouse, mode transitions, and camera edges."""
from __future__ import annotations

from time import perf_counter
from typing import Callable

from ..contracts import ControlBusy
from .contracts import Box, InputSummary, LivePolicy, ReflexDevice, SubPolicy, TimedAction
from .input_helpers import CameraSmoother, DriverTelemetry, ScheduledHold
from .local_reflex import ReflexHit


class InputDriver:
    """Single-thread 125Hz executor for continuous movement, combos, sub-modes, camera pans, and reflexes."""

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

        self._base_policy: LivePolicy | None = None
        self._modes: dict[str, SubPolicy] = {}
        self._active_mode_name: str = ''
        self._active_mode: SubPolicy | None = None
        self._active_mode_since: float = 0.0
        self._active_actions: list[TimedAction] = []
        self._active_repeat: bool = False
        self._active_repeat_gap_ms: int = 80
        self._move_held: set[str] = set()
        self._move_end: float | None = None
        self._move_pending: set[str] = set()
        self._move_start: float | None = None
        self._move_pending_ms: int | None = None
        self._action_held: set[str] = set()
        self._opening_queue: list[ScheduledHold] = []
        self._queue: list[ScheduledHold] = []
        self._cycle_end: float = 0.0
        self._reflex_holds: list[ScheduledHold] = []
        self._actions_paused_until: float = 0.0
        self._camera = CameraSmoother()
        self._telemetry = DriverTelemetry(self.clock())

    @property
    def active_mode_name(self) -> str:
        return self._active_mode_name

    @property
    def active_mode(self) -> SubPolicy | None:
        return self._active_mode

    @property
    def active_mode_since(self) -> float:
        return self._active_mode_since

    @property
    def base_modes(self) -> dict[str, SubPolicy]:
        return self._modes

    def record_focus_wait(self) -> None:
        self._telemetry.focus_waits += 1

    def nudge_camera(self, dx: int, dy: int = 0, duration_ms: int = 90) -> None:
        """Apply a smooth relative camera trim without resetting active movement, combos, or modes."""
        if (dx == 0 and dy == 0) or 'move_relative' not in self.allowed:
            return
        self._camera.configure(int(dx), int(dy), max(40, min(400, int(duration_ms))), self.clock())

    def apply_policy(self, policy: LivePolicy) -> None:
        policy.check_controls(self.allowed)
        self._base_policy = policy
        if not policy.keep_modes:
            self._modes = dict(policy.modes)
        self._active_mode_name = ''
        self._active_mode = None
        self._active_mode_since = 0.0
        self._apply_timeline(
            move=policy.move,
            move_ms=policy.move_ms,
            opening_actions=policy.opening_actions,
            actions=policy.actions,
            repeat=policy.repeat,
            repeat_gap_ms=policy.repeat_gap_ms,
            camera_dx=policy.camera_dx,
            camera_dy=policy.camera_dy,
            camera_ms=policy.camera_ms,
        )

    def enter_mode(self, name: str, sub: SubPolicy, hit: ReflexHit | None = None) -> None:
        sub.check_controls(self.allowed)
        now = self.clock()
        self._reflex_holds.clear()
        self._actions_paused_until = 0.0
        self._active_mode_name = name
        self._active_mode = sub
        self._active_mode_since = now
        self._telemetry.mode_switches.append(f'enter:{name}')
        if hit is not None:
            self._telemetry.reflex_triggers += 1
            self._telemetry.reflex_log.append(f'{hit.trigger}->mode:{name}({hit.score})')
        self._apply_timeline(
            move=sub.move,
            move_ms=sub.move_ms,
            opening_actions=sub.opening_actions,
            actions=sub.actions,
            repeat=sub.repeat,
            repeat_gap_ms=sub.repeat_gap_ms,
        )

    def exit_mode(self, reason: str = '') -> None:
        if not self._active_mode_name:
            return
        old = self._active_mode_name
        self._active_mode_name = ''
        self._active_mode = None
        self._active_mode_since = 0.0
        self._reflex_holds.clear()
        self._actions_paused_until = 0.0
        self._telemetry.mode_switches.append(f'exit:{old}({reason})' if reason else f'exit:{old}')
        base = self._base_policy
        if base is not None:
            self._apply_timeline(
                move=base.move,
                move_ms=base.move_ms,
                opening_actions=[],
                actions=base.actions,
                repeat=base.repeat,
                repeat_gap_ms=base.repeat_gap_ms,
            )

    def _apply_timeline(
        self,
        *,
        move: list[str],
        move_ms: int | None,
        opening_actions: list[TimedAction],
        actions: list[TimedAction],
        repeat: bool,
        repeat_gap_ms: int,
        camera_dx: int = 0,
        camera_dy: int = 0,
        camera_ms: int = 180,
    ) -> None:
        now = self.clock()
        self._active_actions = list(actions)
        self._active_repeat = repeat
        self._active_repeat_gap_ms = repeat_gap_ms

        target_move = set(move)
        self._move_pending.clear()
        self._move_start = None
        self._move_pending_ms = None
        defer_move = bool(target_move) and not repeat and camera_ms > 0 and (abs(camera_dx) >= 60 or abs(camera_dy) >= 60)
        if defer_move:
            for key in list(self._move_held):
                self._release(key, from_move=True)
            self._move_end = None
            self._move_pending = set(target_move)
            self._move_start = now + camera_ms / 1000.0 + 0.08
            self._move_pending_ms = move_ms
        else:
            for key in list(self._move_held - target_move):
                self._release(key, from_move=True)
            for key in sorted(target_move - self._move_held):
                self._press(key, for_move=True)
            self._move_end = (now + move_ms / 1000.0) if (target_move and move_ms is not None) else None

        for key in list(self._action_held):
            if key not in self._move_held:
                self._release(key, from_move=False)
            else:
                self._action_held.discard(key)
        self._opening_queue = self._build_holds(opening_actions, now)
        opening_end = max((item.end_at for item in self._opening_queue), default=now)
        action_origin = (opening_end + 0.04) if self._opening_queue else now
        self._schedule_actions(self._active_actions, action_origin)
        self._camera.configure(camera_dx, camera_dy, camera_ms, now)

    def trigger_reflex(self, hit: ReflexHit) -> None:
        if hit.control is None or hit.control not in self.allowed:
            return
        now = self.clock()
        if now < self._actions_paused_until:
            return
        for key in list(self._action_held):
            if (key != hit.control or hit.delay_ms > 0) and key not in self._move_held:
                self._release(key, from_move=False)
        delay_ms = hit.delay_ms if hit.delay_ms > 0 else (140 if hit.pause_actions_ms >= 600 else 0)
        delay = delay_ms / 1000.0
        holds = [
            ScheduledHold(
                control=hit.control,
                start_at=now + delay,
                end_at=now + delay + hit.hold_ms / 1000.0,
            )
        ]
        if hit.pause_actions_ms >= 600:
            retry_start = now + delay + 0.28
            holds.append(
                ScheduledHold(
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
                        ScheduledHold(
                            control=fa.control,
                            start_at=followup_origin + fa.at_ms / 1000.0,
                            end_at=followup_origin + (fa.at_ms + fa.duration_ms) / 1000.0,
                        )
                    )
        self._reflex_holds = holds
        if hit.pause_actions_ms > 0:
            self._actions_paused_until = max(self._actions_paused_until, now + delay + hit.pause_actions_ms / 1000.0)
        self._telemetry.reflex_triggers += 1
        self._telemetry.reflex_log.append(f'{hit.trigger}->{hit.control}({hit.score})')
        self._tick_hold(self._reflex_holds[0], now)

    def tick(self) -> None:
        now = self.clock()
        self.device.check()

        if self._move_start is not None and now >= self._move_start:
            pending = sorted(self._move_pending)
            self._move_pending.clear()
            self._move_start = None
            pending_ms = self._move_pending_ms
            self._move_pending_ms = None
            for key in pending:
                self._press(key, for_move=True)
            self._move_end = (now + pending_ms / 1000.0) if (pending and pending_ms is not None) else None

        if self._move_end is not None and now >= self._move_end:
            self._move_end = None
            for key in list(self._move_held):
                self._release(key, from_move=True)

        if self._reflex_holds:
            any_alive = False
            for rhold in self._reflex_holds:
                if not rhold.done:
                    self._tick_hold(rhold, now)
                    if not rhold.done:
                        any_alive = True
            if not any_alive:
                self._reflex_holds.clear()
                if self._active_repeat and self._active_actions and now >= self._actions_paused_until:
                    self._schedule_actions(self._active_actions, now)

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
            if all_done and self._active_repeat and self._active_actions and not actions_paused:
                if now >= self._cycle_end + self._active_repeat_gap_ms / 1000.0:
                    self._schedule_actions(self._active_actions, now)

        if self._camera.active:
            dx, dy, yielded = self._camera.tick(self.device, now)
            self._telemetry.cam_x += dx
            self._telemetry.cam_y += dy
            if yielded:
                self._telemetry.player_yielded.append('move_relative')

    def release_all(self) -> None:
        """Unconditionally release every physical key/button held by this driver."""
        held = list(self._move_held | self._action_held)
        self._move_held.clear()
        self._move_end = None
        self._move_pending.clear()
        self._move_start = None
        self._move_pending_ms = None
        self._action_held.clear()
        self._opening_queue.clear()
        self._queue.clear()
        self._reflex_holds.clear()
        self._camera.reset()
        for control in held:
            try:
                self.device.reflex_edge(control, False)
            except Exception:
                self.device.relinquish_reflex(control)

    def harvest_summary(self) -> InputSummary:
        return self._telemetry.harvest(self.clock(), self._move_held, self._active_mode_name)

    def _build_holds(self, actions: list[TimedAction], origin: float) -> list[ScheduledHold]:
        return [
            ScheduledHold(
                control=a.control,
                start_at=origin + a.at_ms / 1000.0,
                end_at=origin + (a.at_ms + a.duration_ms) / 1000.0,
            )
            for a in actions
        ]

    def _schedule_actions(self, actions: list[TimedAction], origin: float) -> None:
        self._queue = self._build_holds(actions, origin)
        self._cycle_end = max((item.end_at for item in self._queue), default=origin)

    def _tick_hold(self, item: ScheduledHold, now: float) -> None:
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
                self._telemetry.player_yielded.append(control)
                return False
            self.device.reflex_edge(control, True)
        except ControlBusy:
            self._telemetry.player_yielded.append(control)
            return False
        if for_move:
            self._move_held.add(control)
        else:
            self._action_held.add(control)
        self._telemetry.dispatched.append(control)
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
