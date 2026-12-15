"""Capture-excluded desktop HUD pill and live action ripple feedback for Computer Use."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time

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
        self._host = None
        self._watcher: threading.Thread | None = None
        self._stop_watcher = threading.Event()
        self._token: HumanInterruptToken | None = None
        self._last_stop_id = ''

    def start(self, token: HumanInterruptToken, *, label: str = 'AgentPark 正在控制桌面', required=False) -> bool:
        if os.name != 'nt' and self._host_factory is None:
            return False
        with self._lock:
            self._token = token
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
        self.update_status(label, required=required)
        return True

    def update_status(self, text: str, *, step: str = '', required=False) -> None:
        with self._lock:
            host = self._host
        if host is None:
            return
        try:
            reply = host.command({'action': 'hud', 'visible': True, 'text': text[:80], 'step': step[:24]})
            if required and not reply.get('hud_visible'):
                raise RuntimeError('Desktop stop HUD is not visible.')
        except Exception as exc:
            if required:
                raise
            LOGGER.debug('Desktop HUD update skipped: %s', exc)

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

    def hide(self) -> None:
        with self._lock:
            host = self._host
        if host is None:
            return
        try:
            host.command({'action': 'hud', 'visible': False, 'text': '', 'step': ''})
        except Exception as exc:
            LOGGER.debug('Desktop HUD hide skipped: %s', exc)

    def close(self) -> None:
        self._stop_watcher.set()
        with self._lock:
            host = self._host
            self._host = None
            self._token = None
            watcher = self._watcher
            self._watcher = None
        if watcher is not None and watcher.is_alive():
            watcher.join(timeout=0.5)
        if host is not None:
            try:
                host.close()
            except Exception:
                pass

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
            time.sleep(0.04)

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
