"""Explicit emergency stop, pause/resume, and physical controls for a shared desktop."""
from __future__ import annotations

from contextlib import contextmanager
import threading
from typing import Any, Callable

from src.runtime_cancellation import (
    CancellationRequested,
    CancellationSignal,
    CombinedCancellationSource,
    raise_if_cancel_requested,
)
from .human_hook_win32 import Win32LowLevelInputMonitor
from .windows_input import AGENTPARK_INPUT_SIGNATURE

GUARD_ERROR_REASONS = frozenset({'guard_failed', 'hud_closed'})
_VK_ESCAPE = 0x1B


class HumanOverrideInterrupt(CancellationRequested):
    """Raised when the human operator takes back control or triggers emergency stop."""

    def __init__(self, reason: str, detail: str = '') -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(detail or f'Desktop automation interrupted by user ({reason}).')


class HumanInterruptToken:
    """Thread-safe interrupt and pause token bridging human overrides into runtime cancellation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pause_cond = threading.Condition(self._lock)
        self._signal = CancellationSignal()
        self._reason: str | None = None
        self._detail: str = ''
        self._paused: bool = False
        self._pause_reason: str = ''
        self._pause_callbacks: list[Callable[[bool], None]] = []

    @property
    def signal(self) -> CancellationSignal:
        return self._signal

    @property
    def is_triggered(self) -> bool:
        return self._signal.is_set()

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused and self._reason is None

    @property
    def pause_reason(self) -> str:
        with self._lock:
            return self._pause_reason if self._paused else ''

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    @property
    def detail(self) -> str:
        with self._lock:
            return self._detail

    def on_pause_change(self, callback: Callable[[bool], None]) -> Callable[[], None]:
        with self._lock:
            self._pause_callbacks.append(callback)

        def unregister() -> None:
            with self._lock:
                try:
                    self._pause_callbacks.remove(callback)
                except ValueError:
                    pass

        return unregister

    def _notify_pause(self, callbacks: list[Callable[[bool], None]], paused: bool) -> None:
        for cb in callbacks:
            try:
                cb(paused)
            except Exception:
                pass

    def pause(self, reason: str = 'single_escape') -> bool:
        with self._lock:
            if self._reason is not None or self._paused:
                return False
            self._paused = True
            self._pause_reason = reason
            self._pause_cond.notify_all()
            callbacks = list(self._pause_callbacks)
        self._notify_pause(callbacks, True)
        return True

    def resume(self) -> bool:
        with self._lock:
            if not self._paused:
                return False
            self._paused = False
            self._pause_reason = ''
            self._pause_cond.notify_all()
            callbacks = list(self._pause_callbacks)
        self._notify_pause(callbacks, False)
        return True

    def toggle_pause(self, reason: str = 'single_escape') -> bool:
        with self._lock:
            if self._reason is not None:
                return False
            self._paused = not self._paused
            self._pause_reason = reason if self._paused else ''
            paused = self._paused
            self._pause_cond.notify_all()
            callbacks = list(self._pause_callbacks)
        self._notify_pause(callbacks, paused)
        return paused

    def wait_if_paused(self, cancel: Any = None, *, poll_sec: float = 0.05) -> None:
        while True:
            self.raise_if_triggered()
            raise_if_cancel_requested(cancel)
            with self._lock:
                if not self._paused or self._reason is not None:
                    break
                self._pause_cond.wait(timeout=poll_sec)
        self.raise_if_triggered()
        raise_if_cancel_requested(cancel)

    def trigger(self, reason: str, detail: str = '') -> bool:
        with self._lock:
            if self._reason is not None:
                return False
            self._reason = reason
            self._detail = detail or f'Interrupted by user ({reason}).'
            was_paused = self._paused
            self._paused = False
            self._pause_reason = ''
            self._pause_cond.notify_all()
            callbacks = list(self._pause_callbacks) if was_paused else []
        self._signal.set()
        if callbacks:
            self._notify_pause(callbacks, False)
        return True

    def combine(self, upstream_cancel: Any):
        if upstream_cancel is None:
            return self._signal
        return CombinedCancellationSource((upstream_cancel, self._signal))

    def raise_if_triggered(self) -> None:
        if self.is_triggered:
            raise HumanOverrideInterrupt(self.reason or 'user_interrupt', self.detail)


class HumanOverrideDetector:
    """Deterministic state machine separating signed AgentPark input from human overrides.

    Single human Escape toggles pause (pauses immediately; resumes after the double-Esc window so a
    rapid double-Esc while paused escalates straight to emergency stop without leaking input).
    Rapid double human Escape always stops immediately.
    """

    def __init__(
        self,
        token: HumanInterruptToken,
        *,
        double_escape_window_sec: float = 0.45,
        input_signature: int = AGENTPARK_INPUT_SIGNATURE,
        enable_single_escape_pause: bool = True,
        deferred_resume: bool = True,
    ) -> None:
        self.token = token
        self.double_escape_window_sec = double_escape_window_sec
        self.input_signature = input_signature
        self.enable_single_escape_pause = enable_single_escape_pause
        self.deferred_resume = deferred_resume
        self._lock = threading.Lock()
        self._last_escape_at: float | None = None
        self._resume_timer: threading.Timer | None = None

    def close(self) -> None:
        with self._lock:
            timer, self._resume_timer = self._resume_timer, None
        if timer is not None:
            timer.cancel()

    def _cancel_resume_timer_locked(self) -> None:
        timer, self._resume_timer = self._resume_timer, None
        if timer is not None:
            timer.cancel()

    def is_agent_input(self, extra_info: int, injected: bool) -> bool:
        return injected and (extra_info & 0xFFFFFFFF) == self.input_signature

    def on_key_down(self, vk_code: int, extra_info: int, injected: bool, now: float) -> bool:
        if self.is_agent_input(extra_info, injected):
            return False
        if vk_code != _VK_ESCAPE:
            return False
        with self._lock:
            if self._last_escape_at is not None and (now - self._last_escape_at) <= self.double_escape_window_sec:
                self._last_escape_at = None
                self._cancel_resume_timer_locked()
                stop = True
                action = 'stop'
            else:
                self._last_escape_at = now
                stop = False
                if not self.enable_single_escape_pause:
                    action = 'none'
                elif not self.token.is_paused:
                    self._cancel_resume_timer_locked()
                    action = 'pause'
                elif self.deferred_resume:
                    self._cancel_resume_timer_locked()
                    timer = threading.Timer(self.double_escape_window_sec, self._finish_deferred_resume)
                    timer.daemon = True
                    self._resume_timer = timer
                    timer.start()
                    action = 'defer_resume'
                else:
                    action = 'resume'
        if stop:
            return self.token.trigger('double_escape', 'User pressed Escape twice to stop desktop control.')
        if action == 'pause':
            self.token.pause('single_escape')
        elif action == 'resume':
            self.token.resume()
        return False

    def _finish_deferred_resume(self) -> None:
        with self._lock:
            self._resume_timer = None
        if not self.token.is_triggered:
            self.token.resume()


class HumanInputGuard:
    """Ordinary physical input coexists with agent input. Single-Esc pauses; Double-Esc stops."""

    def __init__(
        self,
        *,
        enable_os_hooks: bool = True,
        double_escape_window_sec: float = 0.45,
    ) -> None:
        self.enable_os_hooks = enable_os_hooks
        self.double_escape_window_sec = double_escape_window_sec

    @contextmanager
    def session(self, upstream_cancel: Any = None, *, token: HumanInterruptToken | None = None):
        interrupt_token = token or HumanInterruptToken()
        detector = HumanOverrideDetector(
            interrupt_token,
            double_escape_window_sec=self.double_escape_window_sec,
        )
        monitor = Win32LowLevelInputMonitor(detector) if self.enable_os_hooks else None
        try:
            if monitor is not None and not monitor.start():
                interrupt_token.trigger('guard_failed', 'Cannot install desktop input monitor.')
            interrupt_token.raise_if_triggered()
            yield interrupt_token, interrupt_token.combine(upstream_cancel), monitor
        finally:
            detector.close()
            if monitor is not None:
                monitor.stop()
