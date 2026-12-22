"""Persistent HUD pill and Escape pause/stop guard across sequential direct desktop calls."""
from __future__ import annotations

from contextlib import contextmanager
import os
import threading
from typing import Any, Callable

from src.runtime_cancellation import CancellationRequested, register_cancel_callback
from .human_guard import (
    HumanInterruptToken,
    HumanOverrideDetector,
    HumanOverrideInterrupt,
    Win32LowLevelInputMonitor,
)
from .overlay_hud import DesktopOverlayHud, acquire_shared_hud


class _OwnerDirectSession:
    def __init__(
        self,
        owner: str,
        *,
        hud: DesktopOverlayHud | None,
        enable_os_hooks: bool,
        double_escape_window_sec: float,
    ) -> None:
        self.owner = owner
        self.token = HumanInterruptToken()
        self.detector = HumanOverrideDetector(
            self.token,
            double_escape_window_sec=double_escape_window_sec,
        )
        self.monitor = Win32LowLevelInputMonitor(self.detector) if enable_os_hooks else None
        self.hud = hud
        self.hud_started = False
        self.in_flight = 0
        self.idle_timer: threading.Timer | None = None
        self._unsub_cancel = None

    def start(self, label: str) -> None:
        if self.monitor is not None and not self.monitor.start():
            self.monitor = None
        if self.hud is not None:
            self.hud_started = self.hud.start(self.token, label=label, required=False)
            if self.hud_started and self._unsub_cancel is None:
                self._unsub_cancel = register_cancel_callback(self.token.signal, self._on_triggered)

    def ensure_hud(self, label: str) -> None:
        if self.hud is None:
            return
        if self.hud_started and self.hud.is_active_for(self.token):
            self.hud.update_status(label, step='', token=self.token)
            return
        self.hud_started = self.hud.start(self.token, label=label, required=False)
        if self.hud_started and self._unsub_cancel is None:
            self._unsub_cancel = register_cancel_callback(self.token.signal, self._on_triggered)

    def _on_triggered(self) -> None:
        # Immediately hide HUD on Double-Esc / Stop even during LLM thinking gaps,
        # while keeping self.token latched so the very next tool call returns interrupted_by_user.
        if self.hud is not None and self.hud_started:
            self.hud_started = False
            threading.Thread(
                target=self.hud.hide,
                kwargs={'token': self.token},
                name='computer-use-hud-stop-hide',
                daemon=True,
            ).start()

    def cancel_idle(self) -> None:
        timer, self.idle_timer = self.idle_timer, None
        if timer is not None:
            timer.cancel()

    def close(self, *, keep_hud: bool = False) -> None:
        self.cancel_idle()
        unsub, self._unsub_cancel = self._unsub_cancel, None
        if callable(unsub):
            unsub()
        self.detector.close()
        if self.monitor is not None:
            self.monitor.stop()
            self.monitor = None
        if self.hud is not None and self.hud_started:
            if not keep_hud or self.token.is_triggered:
                self.hud.hide(token=self.token)
            self.hud_started = False


class DirectDesktopSessionManager:
    """Keep the top HUD pill and Esc pause/stop hook alive across direct tool calls."""

    def __init__(
        self,
        *,
        idle_timeout_sec: float = 25.0,
        double_escape_window_sec: float = 0.45,
        hud_factory: Callable[[], DesktopOverlayHud] | None = None,
        enabled: Callable[[], bool] | None = None,
    ) -> None:
        self.idle_timeout_sec = idle_timeout_sec
        self.double_escape_window_sec = double_escape_window_sec
        self._hud_factory = hud_factory or acquire_shared_hud
        self._enabled = enabled or (lambda: os.name == 'nt' and not os.environ.get('PYTEST_CURRENT_TEST'))
        self._lock = threading.Lock()
        self._sessions: dict[str, _OwnerDirectSession] = {}

    def _close_locked(self, owner: str, *, keep_hud: bool = False) -> _OwnerDirectSession | None:
        session = self._sessions.pop(owner, None)
        if session is not None:
            session.close(keep_hud=keep_hud)
        return session

    def _on_idle_expire(self, owner: str, expected: _OwnerDirectSession) -> None:
        with self._lock:
            current = self._sessions.get(owner)
            if current is not expected or current.in_flight > 0 or current.token.is_paused:
                if current is expected and current.token.is_paused and not current.token.is_triggered:
                    self._schedule_idle_locked(owner, current)
                return
            self._sessions.pop(owner, None)
        expected.close(keep_hud=False)

    def _schedule_idle_locked(self, owner: str, session: _OwnerDirectSession) -> None:
        session.cancel_idle()
        if self.idle_timeout_sec <= 0:
            return
        timer = threading.Timer(self.idle_timeout_sec, self._on_idle_expire, args=(owner, session))
        timer.daemon = True
        session.idle_timer = timer
        timer.start()

    def close(self, owner: str, *, keep_hud: bool = False) -> tuple[str | None, str]:
        reason, detail, _release = self.suspend(owner, keep_hud=keep_hud)
        return reason, detail

    def suspend(self, owner: str, *, keep_hud: bool = False) -> tuple[str | None, str, Callable[[], None]]:
        with self._lock:
            session = self._sessions.pop(owner, None)
        if session is None:
            return None, '', (lambda: None)
        reason, detail = session.token.reason, session.token.detail
        kept_hud = bool(keep_hud and session.hud is not None and session.hud_started and not session.token.is_triggered)
        session.close(keep_hud=keep_hud)
        if kept_hud:
            hud, token = session.hud, session.token
            return reason, detail, (lambda: hud.hide(token=token))
        return reason, detail, (lambda: None)

    @contextmanager
    def call_scope(
        self,
        owner: str,
        method: str,
        upstream_cancel: Any,
        *,
        service: Any = None,
        enable_os_hooks: bool = True,
    ):
        if not self._enabled():
            yield None, upstream_cancel, None
            return

        label = f'直接控制桌面 · {method}'
        created = False
        with self._lock:
            session = self._sessions.get(owner)
            if session is not None and session.token.is_triggered:
                reason, detail = session.token.reason or 'double_escape', session.token.detail
                self._sessions.pop(owner, None)
                session.close(keep_hud=False)
                raise HumanOverrideInterrupt(reason, detail)
            if session is None:
                session = _OwnerDirectSession(
                    owner,
                    hud=self._hud_factory(),
                    enable_os_hooks=enable_os_hooks,
                    double_escape_window_sec=self.double_escape_window_sec,
                )
                self._sessions[owner] = session
                created = True
            session.cancel_idle()
            session.in_flight += 1

        if created:
            session.start(label)
        else:
            session.ensure_hud(label)

        listener_attached = False
        if service is not None and session.hud is not None and session.hud_started:
            service.add_listener(session.hud)
            listener_attached = True

        cancel = session.token.combine(upstream_cancel)
        try:
            session.token.wait_if_paused(upstream_cancel)
            yield session.token, cancel, session.monitor
            session.token.raise_if_triggered()
        except CancellationRequested:
            if session.token.is_triggered:
                self.close(owner, keep_hud=False)
                session.token.raise_if_triggered()
            raise
        finally:
            if listener_attached:
                service.remove_listener(session.hud)
            should_close = False
            with self._lock:
                session.in_flight = max(0, session.in_flight - 1)
                if session.token.is_triggered:
                    if self._sessions.get(owner) is session:
                        self._sessions.pop(owner, None)
                    should_close = True
                elif self._sessions.get(owner) is session and session.in_flight == 0:
                    if session.hud is not None and session.hud_started:
                        session.hud.update_status('AgentPark 正在控制桌面 · 等待下一步', step='', token=session.token)
                    self._schedule_idle_locked(owner, session)
            if should_close:
                session.close(keep_hud=False)
