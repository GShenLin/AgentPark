"""Signal mailbox parsing, worker pool lifecycle, and signal dispatch for DesktopOverlayHud."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import threading

from .overlay_hud_protocol import (
    DEFAULT_HUD_LABEL,
    HudHostState,
    build_hud_hide_payload,
    build_hud_status,
    close_host,
    confirm_hud_hidden,
    confirm_hud_visible,
    format_action_start,
    format_sequence_step,
    host_has_exited,
    raise_or_log_baseline_error,
    reply_confirms_hidden,
    send_annotation_command,
    send_hide_command,
    send_start_show,
)

LOGGER = logging.getLogger(__name__)

__all__ = [
    'DEFAULT_HUD_LABEL',
    'HudHostState',
    'HudWorkerPool',
    'build_hud_hide_payload',
    'build_hud_status',
    'capture_signal_baseline',
    'close_host',
    'confirm_hud_hidden',
    'confirm_hud_visible',
    'deliver_signal_notification',
    'dispatch_handoff_notification',
    'drain_active_signals',
    'format_action_start',
    'format_sequence_step',
    'host_has_exited',
    'process_mailbox_signals',
    'raise_or_log_baseline_error',
    'read_signal_id_active',
    'read_signal_id_strict',
    'reply_confirms_hidden',
    'run_mailbox_watcher',
    'run_status_writer',
    'send_annotation_command',
    'send_hide_command',
    'send_start_show',
    'sync_active_signals',
]


def read_signal_id_strict(path: Path) -> str | None:
    """Return non-empty string signal id if file exists, None if absent, or raise on invalid/unreadable content."""
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError('Signal payload must be a JSON object.')
    signal_id = payload.get('id')
    if not isinstance(signal_id, str) or not signal_id.strip():
        raise ValueError('Signal payload must include a non-empty string id.')
    return signal_id


def read_signal_id_active(path: Path) -> str | None:
    """Read an active task's signal file, retrying once immediately on transient sharing denial."""
    try:
        return read_signal_id_strict(path)
    except PermissionError:
        return read_signal_id_strict(path)


def capture_signal_baseline(mailbox: Path) -> tuple[str | None, str | None]:
    """Read existing stop/pause signal ids strictly so transient read errors are never masked as absent."""
    stop_id = read_signal_id_strict(mailbox / 'stop.json')
    try:
        pause_id = read_signal_id_strict(mailbox / 'pause.json')
    except ValueError as exc:
        LOGGER.debug('Desktop pause baseline unreadable: %s', exc)
        pause_id = None
    return stop_id, pause_id


class HudWorkerPool:
    """Own generation-scoped status writer and host-scoped mailbox watcher threads."""

    def __init__(self) -> None:
        self.watcher: threading.Thread | None = None
        self.watcher_gen = 0
        self.watcher_host = None
        self.watcher_stop: threading.Event | None = None
        self.watcher_in_callback = False
        self.writer: threading.Thread | None = None
        self.writer_gen = 0
        self.writer_stop: threading.Event | None = None
        self.writer_in_callback = False
        self._retiring: list[tuple[threading.Thread, threading.Event]] = []

    def _track_retiring(self, thread: threading.Thread | None, stop_ev: threading.Event | None) -> None:
        if stop_ev is not None:
            stop_ev.set()
        self._retiring = [(t, ev) for t, ev in self._retiring if t.is_alive()]
        if thread is not None and stop_ev is not None and thread.is_alive():
            self._retiring.append((thread, stop_ev))

    def retire_watcher_locked(self, *, only_gen: int | None = None) -> None:
        if only_gen is not None and self.watcher_gen != only_gen:
            return
        self._track_retiring(self.watcher, self.watcher_stop)
        self.watcher = self.watcher_host = self.watcher_stop = None
        self.watcher_in_callback = False

    def retire_writer_locked(self, *, only_gen: int | None = None) -> None:
        if only_gen is not None and self.writer_gen != only_gen:
            return
        self._track_retiring(self.writer, self.writer_stop)
        self.writer = self.writer_stop = None
        self.writer_in_callback = False

    def ensure_locked(self, hud, host) -> None:
        if (
            self.watcher is None
            or not self.watcher.is_alive()
            or self.watcher_host is not host
            or self.watcher_stop is None
            or self.watcher_stop.is_set()
            or self.watcher_in_callback
        ):
            self.retire_watcher_locked()
            self.watcher_gen += 1
            stop_event = threading.Event()
            self.watcher_host, self.watcher_stop = host, stop_event
            self.watcher = threading.Thread(
                target=run_mailbox_watcher,
                args=(hud, self.watcher_gen, host, stop_event),
                name='computer-use-hud-stop',
                daemon=True,
            )
            self.watcher.start()

        if (
            self.writer is None
            or not self.writer.is_alive()
            or self.writer_stop is None
            or self.writer_stop.is_set()
            or self.writer_in_callback
        ):
            self.retire_writer_locked()
            self.writer_gen += 1
            writer_stop = threading.Event()
            self.writer_stop = writer_stop
            self.writer = threading.Thread(
                target=run_status_writer,
                args=(hud, self.writer_gen, writer_stop),
                name='computer-use-hud-status',
                daemon=True,
            )
            self.writer.start()

    def stop_all_locked(self):
        watcher, writer = self.watcher, self.writer
        self.retire_watcher_locked()
        self.retire_writer_locked()
        for _, stop_ev in self._retiring:
            stop_ev.set()
        self._retiring.clear()
        return watcher, writer

    @staticmethod
    def join_stopped(watcher: threading.Thread | None, writer: threading.Thread | None) -> None:
        if watcher is not None and watcher.is_alive():
            watcher.join(timeout=0.5)
        if writer is not None:
            writer.join(timeout=5.5)  # AnnotationHost.command has a five-second deadline.
            if writer.is_alive():
                LOGGER.error('Desktop HUD writer did not stop after the command deadline.')


def _try_claim_durable_stop(hud, watcher_gen: int | None, host, epoch: int, token, *, from_start: bool = False) -> bool:
    """Claim an already-written valid stop.json for a confirmed active owner before detach/exit."""
    try:
        stop_id = read_signal_id_active(host.mailbox / 'stop.json')
    except (OSError, ValueError) as exc:
        LOGGER.debug('Desktop stop read before detach skipped: %s', exc)
        return False
    return bool(stop_id and hud._claim_signal(watcher_gen, host, epoch, token, 'stop', stop_id, from_start=from_start))


def run_status_writer(hud, writer_gen: int, writer_stop: threading.Event) -> None:
    """Drain coalesced HUD status updates for a single writer generation."""
    while True:
        job = hud._next_write_job(writer_gen, writer_stop)
        if job is None:
            return
        host, token, required, epoch, payload = job
        error: Exception | None = None
        try:
            confirm_hud_visible(host.command(payload))
        except Exception as exc:
            error = exc
        stop_claimed = error is not None and _try_claim_durable_stop(hud, None, host, epoch, token)
        old_unsub, should_trigger = hud._finish_write_job(
            writer_gen, epoch, token, required, error, notify_pending=stop_claimed
        )
        try:
            if callable(old_unsub):
                old_unsub()
            if stop_claimed:
                deliver_signal_notification(hud, token, 'stop', None)
            elif error is not None:
                if should_trigger:
                    try:
                        token.trigger('guard_failed', f'Desktop stop HUD unavailable: {error}')
                    except Exception:
                        LOGGER.exception('Desktop HUD guard_failed observer failed.')
                else:
                    LOGGER.debug('Desktop HUD update skipped: %s', error)
        finally:
            hud._end_writer_callback(writer_gen)


def _read_pause_id(mailbox: Path, *, active: bool) -> str | None:
    try:
        return (read_signal_id_active if active else read_signal_id_strict)(mailbox / 'pause.json')
    except (OSError, ValueError) as exc:
        LOGGER.debug('Desktop pause signal unreadable: %s', exc)
        return None


def _notify_host_exit(hud, watcher_gen: int | None, host) -> None:
    exit_token, old_unsub, req = hud._handle_host_exit(watcher_gen, host)
    if callable(old_unsub):
        old_unsub()
    if req and exit_token is not None:
        try:
            exit_token.trigger('hud_closed', 'Desktop HUD process exited.')
        except Exception:
            LOGGER.exception('Desktop HUD hud_closed observer failed.')


def drain_active_signals(hud, host, epoch: int, token, *, keep_starting: bool = False) -> tuple[str, object]:
    """Read and atomically claim mailbox stop/pause signals without running external callbacks."""
    try:
        stop_id = read_signal_id_active(host.mailbox / 'stop.json')
    except (OSError, ValueError) as exc:
        was_current, cleanup_epoch, old_unsub, req = hud._handle_unreadable_stop(
            None, host, epoch, token, keep_starting=keep_starting
        )
        if not was_current:
            return 'none', None
        LOGGER.error('Desktop stop signal unreadable: %s', exc)
        return 'unreadable_stop', (cleanup_epoch, old_unsub, req)
    if stop_id and hud._claim_signal(None, host, epoch, token, 'stop', stop_id, from_start=keep_starting):
        return 'stop', None
    pause_id = _read_pause_id(host.mailbox, active=True)
    if pause_id and hud._claim_signal(None, host, epoch, token, 'pause', pause_id, from_start=keep_starting):
        return 'pause', None
    return 'none', None


def process_mailbox_signals(hud, watcher_gen: int, host, epoch: int, token, *, allow_transient_perm: bool) -> str:
    """Read and atomically deliver stop/pause signals once. Returns 'ok', 'retry_perm', or 'exit'."""
    try:
        stop_id = read_signal_id_strict(host.mailbox / 'stop.json')
    except (OSError, ValueError) as exc:
        if isinstance(exc, PermissionError) and allow_transient_perm:
            LOGGER.debug('Desktop stop signal temporarily inaccessible; will retry once: %s', exc)
            return 'retry_perm'
        was_current, _, old_unsub, req = hud._handle_unreadable_stop(watcher_gen, host, epoch, token)
        if not was_current:
            return 'ok'
        LOGGER.error('Desktop stop signal unreadable: %s', exc)
        deliver_signal_notification(hud, token, 'guard_failed' if req else 'unsub', old_unsub)
        return 'exit'
    if stop_id and hud._claim_signal(watcher_gen, host, epoch, token, 'stop', stop_id):
        try:
            deliver_signal_notification(hud, token, 'stop', None)
        finally:
            hud._end_watcher_callback(watcher_gen)
        return 'ok'
    pause_id = _read_pause_id(host.mailbox, active=False)
    if pause_id and hud._claim_signal(watcher_gen, host, epoch, token, 'pause', pause_id):
        try:
            deliver_signal_notification(hud, token, 'pause', None)
        finally:
            hud._end_watcher_callback(watcher_gen)
    return 'ok'


def deliver_signal_notification(hud, token, kind: str, extra: object) -> None:
    """Invoke deferred token notifications outside HUD/manager locks and start slots."""
    if kind == 'stop':
        try:
            token.trigger('hud_stop_button', 'User clicked the desktop HUD Stop button.')
        except Exception:
            LOGGER.exception('Desktop HUD stop observer failed after signal publication.')
        finally:
            hud._finish_pending_signal(token, 'stop')
    elif kind == 'pause':
        try:
            if hasattr(token, 'toggle_pause'):
                token.toggle_pause('hud_pause_button')
        except Exception:
            LOGGER.exception('Desktop HUD pause observer failed after signal publication.')
        finally:
            hud._finish_pending_signal(token, 'pause')
    elif kind == 'hud_closed':
        if callable(extra):
            extra()
        try:
            token.trigger('hud_closed', 'Desktop HUD process exited.')
        except Exception:
            LOGGER.exception('Desktop HUD hud_closed observer failed.')
    elif kind == 'guard_failed':
        if callable(extra):
            extra()
        try:
            token.trigger('guard_failed', 'Desktop stop signal unreadable.')
        except Exception:
            LOGGER.exception('Desktop HUD guard_failed observer failed.')
    elif kind == 'unsub' and callable(extra):
        extra()


def dispatch_handoff_notification(hud, token, kind: str, extra: object = None) -> None:
    """Deliver a claimed signal on a dedicated thread so external observers never stall or corrupt callers."""
    threading.Thread(
        target=deliver_signal_notification,
        args=(hud, token, kind, extra),
        name='computer-use-hud-notify',
        daemon=True,
    ).start()


def sync_active_signals(hud, token) -> None:
    """Settle already-published or in-flight mailbox signals for an active token outside locks."""
    target = hud._await_sync_target(token, need_active=True)
    if target is None:
        return
    host, epoch = target
    if host_has_exited(host):
        if _try_claim_durable_stop(hud, None, host, epoch, token):
            dispatch_handoff_notification(hud, token, 'stop')
            hud._await_sync_target(token, need_active=False)
        _notify_host_exit(hud, None, host)
        hud._await_sync_target(token, need_active=False)
        return
    action, extra = drain_active_signals(hud, host, epoch, token, keep_starting=False)
    if action == 'unreadable_stop':
        _, drain_unsub, drain_req = extra
        deliver_signal_notification(hud, token, 'guard_failed' if drain_req else 'unsub', drain_unsub)
    elif action in ('stop', 'pause'):
        dispatch_handoff_notification(hud, token, action)
    hud._await_sync_target(token, need_active=False)


def run_mailbox_watcher(hud, watcher_gen: int, host, stop_event: threading.Event) -> None:
    """Monitor host exit and mailbox stop/pause signals for one host-scoped watcher generation."""
    perm_epoch, perm_failures = -1, 0
    while not stop_event.is_set():
        snapshot = hud._watcher_snapshot(watcher_gen, host)
        if snapshot is None:
            return
        epoch, token = snapshot
        if host_has_exited(host):
            if token is not None and _try_claim_durable_stop(hud, watcher_gen, host, epoch, token):
                try:
                    deliver_signal_notification(hud, token, 'stop', None)
                finally:
                    hud._end_watcher_callback(watcher_gen)
            _notify_host_exit(hud, watcher_gen, host)
            return
        if token is not None:
            if epoch != perm_epoch:
                perm_epoch, perm_failures = epoch, 0
            outcome = process_mailbox_signals(
                hud, watcher_gen, host, epoch, token, allow_transient_perm=(perm_failures == 0)
            )
            if outcome == 'exit':
                return
            perm_failures = perm_failures + 1 if outcome == 'retry_perm' else 0
        else:
            perm_epoch, perm_failures = -1, 0
        stop_event.wait(0.01)
