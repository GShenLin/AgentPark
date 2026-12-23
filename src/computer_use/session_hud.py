"""Persistent HUD pill and Escape pause/stop guard across sequential direct desktop calls."""
from __future__ import annotations

from contextlib import contextmanager
import logging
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

LOGGER = logging.getLogger(__name__)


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
        self._close_lock = threading.Lock()
        self._closed = False

    def _bind_started_hud(self) -> None:
        hide_closed = False
        need_register = False
        with self._close_lock:
            if self._closed:
                hide_closed = self.hud is not None
            else:
                self.hud_started = True
                need_register = self._unsub_cancel is None
        if hide_closed and self.hud is not None:
            self.hud.hide(token=self.token)
            return
        if need_register:
            unsub = register_cancel_callback(self.token.signal, self._on_triggered)
            drop_unsub = False
            with self._close_lock:
                if self._closed or self._unsub_cancel is not None:
                    drop_unsub = True
                else:
                    self._unsub_cancel = unsub
            if drop_unsub and callable(unsub):
                unsub()

    def start(self, label: str) -> None:
        with self._close_lock:
            monitor = None if self._closed else self.monitor
        if monitor is not None and not monitor.start():
            with self._close_lock:
                if self.monitor is monitor:
                    self.monitor = None
        elif monitor is not None:
            with self._close_lock:
                stop_now = self._closed
                if stop_now and self.monitor is monitor:
                    self.monitor = None
            if stop_now:
                monitor.stop()
                return
        if self.hud is not None:
            if self.hud.start(self.token, label=label, required=False):
                self._bind_started_hud()

    def ensure_hud(self, label: str) -> None:
        if self.hud is None:
            return
        if self.hud_started and self.hud.is_active_for(self.token):
            self.hud.sync_signals(self.token)
            if self.token.is_triggered:
                return
            if self.hud.is_active_for(self.token):
                self.hud.update_status(label, step='', token=self.token)
                return
        if self.hud.start(self.token, label=label, required=False):
            self._bind_started_hud()
        else:
            with self._close_lock:
                self.hud_started = False

    def _on_triggered(self) -> None:
        # Immediately hide HUD on Double-Esc / Stop even during LLM thinking gaps,
        # while keeping self.token latched so the very next tool call returns interrupted_by_user.
        with self._close_lock:
            if self.hud is None or not self.hud_started:
                return
            self.hud_started = False
            hud, token = self.hud, self.token
        threading.Thread(
            target=hud.hide,
            kwargs={'token': token},
            name='computer-use-hud-stop-hide',
            daemon=True,
        ).start()

    def cancel_idle(self) -> None:
        with self._close_lock:
            timer, self.idle_timer = self.idle_timer, None
        if timer is not None:
            timer.cancel()

    def close(self, *, keep_hud: bool = False) -> None:
        with self._close_lock:
            self._closed = True
            timer, self.idle_timer = self.idle_timer, None
            unsub, self._unsub_cancel = self._unsub_cancel, None
            monitor, self.monitor = self.monitor, None
            hud_was_started = self.hud_started
            if hud_was_started:
                self.hud_started = False
        should_hide = bool(self.hud is not None and hud_was_started and (not keep_hud or self.token.is_triggered))
        if timer is not None:
            timer.cancel()
        try:
            if callable(unsub):
                unsub()
        finally:
            try:
                self.detector.close()
            finally:
                try:
                    if monitor is not None:
                        monitor.stop()
                finally:
                    if should_hide and self.hud is not None:
                        self.hud.hide(token=self.token)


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
        with session._close_lock:
            if session._closed:
                return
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
        sync_error: Exception | None = None
        try:
            if session.hud is not None:
                session.hud.sync_signals(session.token)
        except Exception as exc:
            sync_error = exc
        finally:
            reason, detail = session.token.reason, session.token.detail
            kept_hud = bool(
                sync_error is None
                and keep_hud
                and session.hud is not None
                and session.hud_started
                and not session.token.is_triggered
            )
            session.close(keep_hud=kept_hud)
        if sync_error is not None:
            if session.token.is_triggered:
                LOGGER.error('Direct desktop HUD signal sync failed after stop publication.', exc_info=sync_error)
                return reason, detail, (lambda: None)
            raise sync_error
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
        stale_triggered: _OwnerDirectSession | None = None
        with self._lock:
            session = self._sessions.get(owner)
            if session is not None and session.token.is_triggered:
                stale_triggered = self._sessions.pop(owner, None)
            else:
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

        if stale_triggered is not None:
            reason, detail = stale_triggered.token.reason or 'double_escape', stale_triggered.token.detail
            stale_triggered.close(keep_hud=False)
            raise HumanOverrideInterrupt(reason, detail)

        listener_attached = False
        setup_failed = False
        try:
            try:
                if created:
                    session.start(label)
                else:
                    session.ensure_hud(label)
            except Exception as exc:
                if session.token.is_triggered:
                    LOGGER.exception('Direct desktop session preparation failed after stop publication.')
                    try:
                        session.token.raise_if_triggered()
                    except HumanOverrideInterrupt as interrupt:
                        raise interrupt from exc
                setup_failed = True
                raise

            if service is not None and session.hud is not None and session.hud_started:
                try:
                    service.add_listener(session.hud)
                except Exception:
                    setup_failed = True
                    raise
                listener_attached = True

            try:
                cancel = session.token.combine(upstream_cancel)
            except Exception:
                setup_failed = True
                raise
            session.token.wait_if_paused(upstream_cancel)
            yield session.token, cancel, session.monitor
            session.token.raise_if_triggered()
        except CancellationRequested:
            if session.token.is_triggered:
                session.token.raise_if_triggered()
            raise
        finally:
            if listener_attached:
                service.remove_listener(session.hud)
            should_close = False
            with self._lock:
                session.in_flight = max(0, session.in_flight - 1)
                if session.token.is_triggered or (setup_failed and session.in_flight == 0):
                    if self._sessions.get(owner) is session:
                        self._sessions.pop(owner, None)
                    should_close = True
                elif self._sessions.get(owner) is session and session.in_flight == 0:
                    if session.hud is not None and session.hud_started:
                        session.hud.update_status('AgentPark 正在控制桌面 · 等待下一步', step='', token=session.token)
                    self._schedule_idle_locked(owner, session)
            if should_close:
                session.close(keep_hud=False)
