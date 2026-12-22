"""Capture-excluded desktop HUD pill and live action ripple feedback for Computer Use."""
from __future__ import annotations

import atexit
import json
import logging
import os
from pathlib import Path
import threading

from src.desktop_annotations.host import AnnotationHost
from .human_guard import HumanInterruptToken

LOGGER = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class DesktopOverlayHud:
    """Manage a capture-excluded Electron HUD pill + stop button for active desktop control."""

    def __init__(
        self,
        *,
        root: Path = PROJECT_ROOT,
        host_factory=None,
    ) -> None:
        self.root = root
        self._host_factory = host_factory or (lambda: AnnotationHost(self.root))
        self._lock = threading.Lock()
        self._updates = threading.Condition(self._lock)
        self._pending: dict | None = None
        self._writer: threading.Thread | None = None
        self._writing = False
        self._visible = False
        self._required = False
        self._host = None
        self._watcher: threading.Thread | None = None
        self._stop_watcher = threading.Event()
        self._token: HumanInterruptToken | None = None
        self._unsub_pause = None
        self._last_stop_id = ''
        self._last_pause_id = ''
        self._paused = False
        self._last_text = ''
        self._last_step = ''

    def start(self, token: HumanInterruptToken, *, label: str = 'AgentPark 正在控制桌面', required=False) -> bool:
        if os.name != 'nt' and self._host_factory is None:
            return False
        with self._updates:
            self._pending = None
            self._updates.wait_for(lambda: not self._writing)
            old_unsub, self._unsub_pause = self._unsub_pause, None
            if callable(old_unsub):
                old_unsub()
            self._token = token
            self._paused = bool(token.is_paused)
            self._last_text = label
            self._last_step = ''
            if hasattr(token, 'on_pause_change'):
                self._unsub_pause = token.on_pause_change(self.set_paused)
            if self._host is not None and getattr(self._host, 'process', None) is not None and self._host.process.poll() is not None:
                try:
                    self._host.close()
                except Exception:
                    pass
                self._host = None
            if self._host is None:
                try:
                    self._host = self._host_factory()
                except Exception as exc:
                    if required:
                        raise
                    LOGGER.debug('Desktop HUD unavailable: %s', exc)
                    return False
            self._stop_watcher.clear()
            if self._watcher is None or not self._watcher.is_alive():
                self._watcher = threading.Thread(
                    target=self._watch_stop_file, name='computer-use-hud-stop', daemon=True,
                )
                self._watcher.start()
            host = self._host
        # Confirm the stop control synchronously before any input. Subsequent
        # cosmetic updates must never put Electron's mailbox RTT between two edges.
        self._send_status(host, self._status(label, '', paused=bool(token.is_paused)), required)
        with self._updates:
            self._visible = True
            self._required = required
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(
                    target=self._write_status, name='computer-use-hud-status', daemon=True,
                )
                self._writer.start()
        return True

    @staticmethod
    def _status(text, step, *, paused: bool = False):
        if paused:
            display = '已暂停 · 单击 Esc 继续 / 双击停止'
            step_label = '已暂停'
        else:
            display = text[:80]
            step_label = step[:24]
        return {'action': 'hud', 'visible': True, 'text': display, 'step': step_label, 'paused': paused}

    @staticmethod
    def _send_status(host, payload, required):
        try:
            reply = host.command(payload)
            if required and not reply.get('hud_visible'):
                raise RuntimeError('Desktop stop HUD is not visible.')
        except Exception as exc:
            if required:
                raise
            LOGGER.debug('Desktop HUD update skipped: %s', exc)

    def is_active_for(self, token: HumanInterruptToken) -> bool:
        with self._updates:
            return bool(self._visible and self._token is token)

    def update_status(
        self,
        text: str,
        *,
        step: str = '',
        token: HumanInterruptToken | None = None,
    ) -> None:
        with self._updates:
            if token is not None and self._token is not token:
                return
            self._last_text = text
            self._last_step = step
            if self._visible:
                self._pending = self._status(text, step, paused=self._paused)
                self._updates.notify()

    def set_paused(self, paused: bool) -> None:
        with self._updates:
            self._paused = bool(paused)
            if self._visible:
                self._pending = self._status(self._last_text or 'AgentPark 正在控制桌面', self._last_step, paused=self._paused)
                self._updates.notify()

    def _write_status(self) -> None:
        while True:
            with self._updates:
                self._updates.wait_for(lambda: self._pending is not None or self._stop_watcher.is_set())
                if self._stop_watcher.is_set():
                    return
                payload, self._pending = self._pending, None
                host, token, required = self._host, self._token, self._required
                self._writing = True
            try:
                self._send_status(host, payload, required)
            except Exception as exc:
                token.trigger('guard_failed', f'Desktop stop HUD unavailable: {exc}')
                return
            finally:
                with self._updates:
                    self._writing = False
                    self._updates.notify_all()

    def annotate(self, drawing, bounds, cancel) -> None:
        from src.runtime_cancellation import raise_if_cancel_requested
        from .watch_annotations import project_drawing
        with self._lock:
            host = self._host
        if host is None:
            raise RuntimeError('Observation HUD is no longer active.')
        command = project_drawing(drawing, bounds, host.displays)
        raise_if_cancel_requested(cancel)
        result = host.command(command)
        if drawing.action == 'replace' and not result.get('visible'):
            raise RuntimeError('Annotation host did not confirm visibility.')

    def hide(self, *, token: HumanInterruptToken | None = None) -> None:
        with self._updates:
            if token is not None and self._token is not token:
                return
            self._visible = False
            self._pending = None
            self._paused = False
            self._updates.wait_for(lambda: not self._writing)
            if token is not None and self._token is not token:
                return
            old_unsub, self._unsub_pause = self._unsub_pause, None
            self._token = None
            host = self._host
        if callable(old_unsub):
            old_unsub()
        if host is None:
            return
        try:
            host.command({'action': 'hud', 'visible': False, 'text': '', 'step': '', 'paused': False})
        except Exception as exc:
            LOGGER.debug('Desktop HUD hide skipped: %s', exc)

    def close(self) -> None:
        self._stop_watcher.set()
        with self._updates:
            self._pending = None
            self._visible = False
            self._paused = False
            self._updates.notify_all()
            writer, self._writer = self._writer, None
            host = self._host
            self._host = None
            old_unsub, self._unsub_pause = self._unsub_pause, None
            self._token = None
            watcher = self._watcher
            self._watcher = None
        if callable(old_unsub):
            old_unsub()
        if watcher is not None and watcher.is_alive():
            watcher.join(timeout=0.5)
        if writer is not None:
            writer.join(timeout=5.5)  # AnnotationHost.command has a five-second deadline.
            if writer.is_alive():
                LOGGER.error('Desktop HUD writer did not stop after the command deadline.')
        if host is not None:
            try:
                host.close()
            except Exception:
                LOGGER.warning('Desktop HUD host shutdown failed', exc_info=True)

    def _watch_stop_file(self) -> None:
        while not self._stop_watcher.is_set():
            with self._lock:
                host = self._host
                token = self._token
            if host is None:
                return
            if getattr(host, 'process', None) is not None and host.process.poll() is not None:
                if token is not None:
                    token.trigger('hud_closed', 'Desktop HUD process exited.')
                return
            stop_file = host.mailbox / 'stop.json'
            if stop_file.exists():
                try:
                    payload = json.loads(stop_file.read_text(encoding='utf-8'))
                    stop_id = str(payload.get('id') or '')
                    if stop_id and stop_id != self._last_stop_id:
                        self._last_stop_id = stop_id
                        if token is not None:
                            token.trigger('hud_stop_button', 'User clicked the desktop HUD Stop button.')
                except (OSError, ValueError, AttributeError) as exc:
                    LOGGER.error('Desktop stop signal unreadable: %s', exc)
                    if token is not None:
                        token.trigger('guard_failed', 'Desktop stop signal unreadable.')
                    return
            pause_file = host.mailbox / 'pause.json'
            if pause_file.exists():
                try:
                    payload = json.loads(pause_file.read_text(encoding='utf-8'))
                    pause_id = str(payload.get('id') or '')
                    if pause_id and pause_id != self._last_pause_id:
                        self._last_pause_id = pause_id
                        if token is not None and hasattr(token, 'toggle_pause'):
                            token.toggle_pause('hud_pause_button')
                except (OSError, ValueError, AttributeError) as exc:
                    LOGGER.debug('Desktop pause signal unreadable: %s', exc)
            self._stop_watcher.wait(0.01)

    # ComputerUseService listener callbacks
    def on_action_start(self, payload: dict) -> None:
        method = payload.get('method', 'action')
        title = (payload.get('window') or {}).get('title') or ''
        total = payload.get('total_steps')
        step = f'0/{total}' if total else ''
        label = f'正在操作 {title[:24]} ({method})' if title else f'正在执行 {method}'
        self.update_status(label, step=step)

    def on_sequence_step(self, payload: dict) -> None:
        idx = int(payload.get('step_index', 0)) + 1
        total = int(payload.get('total_steps', 1))
        action = (payload.get('step') or {}).get('action', '')
        self.update_status(f'正在执行桌面序列 · {action}', step=f'{idx}/{total}')

    def on_action_end(self, _payload: dict) -> None:
        pass


_shared_hud_lock = threading.Lock()
_shared_hud: DesktopOverlayHud | None = None


def acquire_shared_hud() -> DesktopOverlayHud:
    """Reuse one warm Electron HUD process across sequential desktop control runs."""
    global _shared_hud
    with _shared_hud_lock:
        if _shared_hud is None:
            _shared_hud = DesktopOverlayHud()
        return _shared_hud


def close_shared_hud() -> None:
    global _shared_hud
    with _shared_hud_lock:
        hud, _shared_hud = _shared_hud, None
    if hud is not None:
        hud.close()


atexit.register(close_shared_hud)
