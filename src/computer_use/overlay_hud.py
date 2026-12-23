"""Capture-excluded desktop HUD pill and live action ripple feedback for Computer Use."""
from __future__ import annotations

import atexit
import logging
import os
from pathlib import Path
import threading

from src.desktop_annotations.host import AnnotationHost
from .human_guard import HumanInterruptToken
from . import overlay_hud_protocol as _proto
from . import overlay_hud_runtime as _rt
from .overlay_hud_runtime import DEFAULT_HUD_LABEL, HudHostState, HudWorkerPool

LOGGER = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class DesktopOverlayHud:
    """Manage a capture-excluded HUD pill + stop button for active desktop control."""

    def __init__(self, *, root: Path = PROJECT_ROOT, host_factory=None) -> None:
        self.root = root
        self._host_factory = host_factory or (lambda: AnnotationHost(self.root))
        self._lock = threading.Lock()
        self._updates = threading.Condition(self._lock)
        self._workers = HudWorkerPool()
        self._host_state = HudHostState()
        self._epoch = self._start_seq = self._waiting_starts = 0
        self._start_owner = self._draining_start_epoch = self._draining_exited_epoch = None
        self._handoff_host = self._handoff_token = self._handoff_epoch = None
        self._pending_signals: dict[tuple[HumanInterruptToken, str], tuple[int, bool | None]] = {}
        self._pending: dict | None = None
        self._writing = self._visible = self._required = self._paused = False
        self._token: HumanInterruptToken | None = None
        self._unsub_pause = None
        self._last_text = self._last_step = ''

    @property
    def _watcher(self) -> threading.Thread | None:
        return self._workers.watcher

    @property
    def last_hide_error(self) -> str | None:
        with self._updates:
            return self._host_state.last_hide_error

    def _detach_active_locked(self):
        self._epoch += 1
        self._draining_start_epoch = self._draining_exited_epoch = None
        self._handoff_host = self._handoff_token = self._handoff_epoch = None
        self._pending = self._token = None
        self._visible = self._required = self._paused = False
        old_unsub, self._unsub_pause = self._unsub_pause, None
        return self._epoch, old_unsub

    def _stop_already_claimed_locked(self, token: HumanInterruptToken) -> bool:
        return bool(getattr(token, 'is_triggered', False) or (token, 'stop') in self._pending_signals)

    def _signal_settled_locked(self, token: HumanInterruptToken) -> bool:
        if getattr(token, 'is_triggered', False):
            return True
        if (token, 'stop') in self._pending_signals:
            return False
        pending_pause = self._pending_signals.get((token, 'pause'))
        return pending_pause is None or bool(getattr(token, 'is_paused', False)) == pending_pause[1]

    def _wait_token_settled_locked(self, token: HumanInterruptToken, extra_predicate=None) -> None:
        while True:
            settled = self._signal_settled_locked(token)
            if settled and (extra_predicate is None or extra_predicate()):
                return
            # Bound wait only while waiting on this same token's in-flight signal publication,
            # so a blocking external observer cannot delay wakeup after token state flips.
            self._updates.wait(0.005 if not settled else None)

    def _record_pending_signal_locked(self, token: HumanInterruptToken, kind: str) -> None:
        count, _ = self._pending_signals.get((token, kind), (0, None))
        expected = None if kind == 'stop' else (not bool(getattr(token, 'is_paused', False)))
        self._pending_signals[(token, kind)] = (count + 1, expected)

    def _finish_pending_signal(self, token: HumanInterruptToken, kind: str) -> None:
        with self._updates:
            count, expected = self._pending_signals.get((token, kind), (0, None))
            if count > 1:
                self._pending_signals[(token, kind)] = (count - 1, expected)
            else:
                self._pending_signals.pop((token, kind), None)
            self._updates.notify_all()

    def _await_sync_target(self, token: HumanInterruptToken, *, need_active: bool = True):
        with self._updates:
            self._wait_token_settled_locked(token)
            if not need_active:
                return None
            if self._visible and self._token is token and self._host_state.host is not None:
                return self._host_state.host, self._epoch
            if self._handoff_token is token and self._handoff_host is not None and self._handoff_epoch is not None:
                return self._handoff_host, self._handoff_epoch
            return None

    def sync_signals(self, token: HumanInterruptToken) -> None:
        """Synchronously settle already-published or in-flight mailbox signals for an active token."""
        _rt.sync_active_signals(self, token)

    def _commit_start_locked(self, host, start_epoch: int, token, label: str, required: bool, sent_paused: bool, current_paused: bool, new_unsub):
        if self._host_state.host is host:
            self._host_state.may_be_visible = True
        if self._epoch != start_epoch or self._host_state.host is not host:
            return False, new_unsub
        self._draining_start_epoch = start_epoch
        self._token, self._visible, self._required, self._paused = token, True, bool(required), current_paused
        self._last_text, self._last_step, self._unsub_pause = label, '', new_unsub
        self._host_state.last_hide_error, self._host_state.cleanup_tokens = None, {token}
        if current_paused != sent_paused:
            self._pending = _rt.build_hud_status(label, '', paused=current_paused)
        return True, None

    def start(self, token: HumanInterruptToken, *, label: str = DEFAULT_HUD_LABEL, required=False) -> bool:
        if os.name != 'nt' and self._host_factory is None:
            return False
        with self._updates:
            self._waiting_starts += 1
            try:
                self._wait_token_settled_locked(token, lambda: getattr(token, 'is_triggered', False) or self._start_owner is None)
            finally:
                self._waiting_starts -= 1
            if getattr(token, 'is_triggered', False):
                return False
            self._start_seq += 1
            start_id = self._start_owner = self._start_seq
            prev_host, prev_token = (self._host_state.host, self._token) if (self._visible and self._token is not None and self._host_state.host is not None) else (None, None)
            start_epoch, old_unsub = self._detach_active_locked()
            if prev_host is not None and prev_token is not None:
                self._handoff_host, self._handoff_token, self._handoff_epoch = prev_host, prev_token, start_epoch
        if callable(old_unsub):
            old_unsub()

        committed = writing_acquired = False
        discard_unsub = new_unsub = active_host = None
        deferred_notifies: list[tuple[str, object]] = []
        try:
            with self._updates:
                self._updates.wait_for(lambda: (not self._writing) or self._epoch != start_epoch or self._start_owner != start_id or getattr(token, 'is_triggered', False))
                if self._handoff_epoch == start_epoch:
                    self._handoff_host = self._handoff_token = self._handoff_epoch = None
                if self._epoch != start_epoch or self._start_owner != start_id or getattr(token, 'is_triggered', False):
                    return False
                self._writing = writing_acquired = True
            host, handoff_notify = _proto.prepare_host_and_baseline(
                self, start_epoch, token, prev_host, prev_token, required=bool(required),
                read_stop=_rt.read_signal_id_strict, read_pause=_rt.read_signal_id_strict,
                read_active_stop=_rt.read_signal_id_active, dispatch_handoff=_rt.dispatch_handoff_notification,
            )
            if _proto.deliver_or_defer_handoff(self, token, handoff_notify, deferred_notifies, _rt.dispatch_handoff_notification):
                return False
            if host is None:
                return False
            with self._updates:
                if self._epoch != start_epoch or self._host_state.host is not host:
                    return False
                sent_paused = bool(token.is_paused)
                payload = _rt.build_hud_status(label, '', paused=sent_paused)
                self._host_state.may_be_visible = True
            confirmed_hidden, show_exc = _rt.send_start_show(host, payload)
            if show_exc is not None:
                _proto.handle_start_show_failure(self, host, start_epoch, confirmed_hidden, show_exc, required=bool(required))
                return False
            if hasattr(token, 'on_pause_change'):
                new_unsub = token.on_pause_change(lambda paused, ep=start_epoch, tok=token: self.set_paused(paused, token=tok, _epoch=ep))
            current_paused = bool(token.is_paused)
            with self._updates:
                committed, discard_unsub = self._commit_start_locked(host, start_epoch, token, label, required, sent_paused, current_paused, new_unsub)
                if committed:
                    new_unsub, active_host = None, host
            if committed and active_host is not None:
                action, payload_info = _rt.drain_active_signals(self, active_host, start_epoch, token, keep_starting=True)
                if action == 'unreadable_stop':
                    cleanup_epoch, drain_unsub, drain_req = payload_info
                    committed = False
                    _proto.cleanup_residual_on_start_failure(self, active_host, cleanup_epoch)
                    deferred_notifies.append(('guard_failed' if drain_req else 'unsub', drain_unsub))
                elif action in ('stop', 'pause'):
                    deferred_notifies.append((action, None))
        finally:
            if committed:
                _proto.claim_start_exit_stop(self, active_host, start_epoch, token, deferred_notifies, _rt._try_claim_durable_stop)
            with self._updates:
                still_active = (
                    committed and self._epoch == start_epoch and self._host_state.host is active_host
                    and self._visible and self._token is token and not _rt.host_has_exited(active_host)
                )
                if committed and not still_active:
                    exited = self._draining_exited_epoch == start_epoch or (active_host is not None and _rt.host_has_exited(active_host))
                    if self._epoch == start_epoch and self._host_state.host is active_host and self._visible:
                        self._host_state.may_be_visible = False
                        self._host_state.cleanup_tokens.clear()
                        _, exit_unsub = self._detach_active_locked()
                        discard_unsub = discard_unsub or exit_unsub
                    committed = False
                    has_stop = any(k == 'stop' for k, _ in deferred_notifies) or self._stop_already_claimed_locked(token)
                    if exited and required and not has_stop:
                        deferred_notifies.append(('hud_closed', None))
                if self._draining_start_epoch == start_epoch: self._draining_start_epoch = None
                if self._draining_exited_epoch == start_epoch: self._draining_exited_epoch = None
                if self._handoff_epoch == start_epoch: self._handoff_host = self._handoff_token = self._handoff_epoch = None
                if self._start_owner == start_id: self._start_owner = None
                if writing_acquired:
                    self._writing = False
                if committed:
                    self._workers.ensure_locked(self, active_host)
                self._updates.notify_all()
            if callable(discard_unsub or new_unsub):
                (discard_unsub or new_unsub)()
            for notify_kind, notify_extra in deferred_notifies:
                _rt.deliver_signal_notification(self, token, notify_kind, notify_extra)
        return committed

    @staticmethod
    def _status(text, step, *, paused: bool = False): return _rt.build_hud_status(text, step, paused=paused)

    @staticmethod
    def _send_status(host, payload) -> None: _rt.confirm_hud_visible(host.command(payload))

    def is_active_for(self, token: HumanInterruptToken) -> bool:
        with self._updates:
            return bool(self._visible and self._token is token)

    def update_status(self, text: str, *, step: str = '', token: HumanInterruptToken | None = None) -> None:
        with self._updates:
            if not self._visible or (token is not None and self._token is not token):
                return
            self._last_text, self._last_step = text, step
            self._pending = _rt.build_hud_status(text, step, paused=self._paused)
            self._updates.notify()

    def set_paused(self, paused: bool, *, token: HumanInterruptToken | None = None, _epoch: int | None = None) -> None:
        with self._updates:
            if not self._visible or (_epoch is not None and self._epoch != _epoch) or (token is not None and self._token is not token):
                return
            self._paused = bool(paused)
            self._pending = _rt.build_hud_status(self._last_text or DEFAULT_HUD_LABEL, self._last_step, paused=self._paused)
            self._updates.notify()

    def _next_write_job(self, writer_gen: int, writer_stop: threading.Event):
        while True:
            with self._updates:
                self._updates.wait_for(lambda: (self._pending is not None and not self._writing and self._start_owner is None) or writer_stop.is_set() or self._workers.writer_gen != writer_gen)
                if writer_stop.is_set() or self._workers.writer_gen != writer_gen:
                    return None
                if not self._visible or self._host_state.host is None or self._token is None:
                    self._pending = None
                    continue
                payload, self._pending, self._writing = self._pending, None, True
                return self._host_state.host, self._token, self._required, self._epoch, payload

    def _finish_write_job(self, writer_gen: int, epoch: int, token: HumanInterruptToken, required: bool, error: Exception | None, *, notify_pending: bool = False):
        old_unsub, should_trigger = None, False
        with self._updates:
            if error is not None and self._epoch == epoch and self._token is token and self._visible:
                _, old_unsub = self._detach_active_locked()
                should_trigger = required and not self._stop_already_claimed_locked(token)
            if (notify_pending or should_trigger or callable(old_unsub)) and self._workers.writer_gen == writer_gen:
                self._workers.writer_in_callback = True
            self._writing = False
            self._updates.notify_all()
        return old_unsub, should_trigger

    def _end_writer_callback(self, writer_gen: int) -> None:
        with self._updates:
            if self._workers.writer_gen == writer_gen:
                self._workers.writer_in_callback = False

    def _watcher_snapshot(self, watcher_gen: int, host):
        with self._updates:
            if self._workers.watcher_gen != watcher_gen or self._host_state.host is not host:
                return None
            if self._handoff_host is host and self._handoff_token is not None and self._handoff_epoch is not None:
                return self._handoff_epoch, self._handoff_token
            return (self._epoch, None) if (self._draining_start_epoch is not None or not self._visible or self._token is None) else (self._epoch, self._token)

    def _matches_target_locked(self, watcher_gen: int | None, host, expected_epoch: int, expected_token: HumanInterruptToken) -> bool:
        if watcher_gen is not None and self._workers.watcher_gen != watcher_gen:
            return False
        if self._host_state.host is host and self._epoch == expected_epoch and self._token is expected_token and self._visible:
            return True
        return bool(self._handoff_host is host and self._handoff_epoch == expected_epoch and self._handoff_token is expected_token)

    def _handle_host_exit(self, watcher_gen: int | None, host):
        with self._updates:
            if watcher_gen is not None:
                self._workers.retire_watcher_locked(only_gen=watcher_gen)
            if self._host_state.host is not host:
                return None, None, False
            if watcher_gen is None:
                self._workers.retire_watcher_locked()
            self._host_state.may_be_visible = False
            self._host_state.cleanup_tokens.clear()
            if not self._visible or self._token is None:
                return None, None, False
            token, required = self._token, self._required
            draining_epoch = self._draining_start_epoch
            _, old_unsub = self._detach_active_locked()
            if draining_epoch is not None:
                self._draining_start_epoch = self._draining_exited_epoch = draining_epoch
                return None, old_unsub, False
            return token, old_unsub, (required and not self._stop_already_claimed_locked(token))

    def _handle_unreadable_stop(self, watcher_gen: int | None, host, expected_epoch: int, expected_token: HumanInterruptToken, *, keep_starting: bool = False):
        with self._updates:
            if not self._matches_target_locked(watcher_gen, host, expected_epoch, expected_token):
                return False, expected_epoch, None, False
            if watcher_gen is not None:
                self._workers.retire_watcher_locked(only_gen=watcher_gen)
            if self._handoff_host is host and self._handoff_epoch == expected_epoch and self._handoff_token is expected_token:
                self._handoff_host = self._handoff_token = self._handoff_epoch = None
                return True, expected_epoch, None, False
            required = self._required
            new_epoch, old_unsub = self._detach_active_locked()
            return True, new_epoch, old_unsub, required

    def _claim_signal(self, watcher_gen: int | None, host, expected_epoch: int, expected_token: HumanInterruptToken, kind: str, signal_id: str, *, from_start: bool = False) -> bool:
        with self._updates:
            matched = self._matches_target_locked(watcher_gen, host, expected_epoch, expected_token) or (
                from_start and watcher_gen is None and self._host_state.host is host and self._draining_exited_epoch == expected_epoch
            )
            if not matched:
                return False
            if kind == 'pause' and self._stop_already_claimed_locked(expected_token):
                return False
            if not self._host_state.claim_signal_id(kind, signal_id):
                return False
            if watcher_gen is not None:
                self._workers.watcher_in_callback = True
            self._record_pending_signal_locked(expected_token, kind)
            return True

    def _end_watcher_callback(self, watcher_gen: int | None) -> None:
        if watcher_gen is not None:
            with self._updates:
                if self._workers.watcher_gen == watcher_gen:
                    self._workers.watcher_in_callback = False

    def annotate(self, drawing, bounds, cancel) -> None:
        with self._lock:
            host = self._host_state.host
        _rt.send_annotation_command(host, drawing, bounds, cancel)

    def hide(self, *, token: HumanInterruptToken | None = None) -> bool:
        return _proto.execute_hide(self, token)

    def close(self) -> None:
        with self._updates:
            self._start_owner = None
            _, old_unsub = self._detach_active_locked()
            self._host_state.reset_tracking()
            watcher, writer = self._workers.stop_all_locked()
            host, self._host_state.host = self._host_state.host, None
            self._updates.notify_all()
        if callable(old_unsub):
            old_unsub()
        self._workers.join_stopped(watcher, writer)
        with self._updates:
            self._updates.wait_for(lambda: not self._writing, timeout=5.5)
        if host is not None:
            _rt.close_host(host, 'Desktop HUD host shutdown failed')

    def on_action_start(self, payload: dict) -> None:
        text, step = _rt.format_action_start(payload)
        self.update_status(text, step=step)
    def on_sequence_step(self, payload: dict) -> None:
        text, step = _rt.format_sequence_step(payload)
        self.update_status(text, step=step)
    def on_action_end(self, _payload: dict) -> None: pass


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
