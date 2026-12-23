"""Deterministic offline tests for shared HUD handoff signals, watcher replacement, and residual cleanup."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use import overlay_hud_runtime as hud_runtime
from src.computer_use.session_hud import DirectDesktopSessionManager
from src.desktop_annotations.host import AnnotationHost


def _post(folder: Path, name: str, payload: dict) -> None:
    tmp, target = folder / f'{name}.tmp', folder / f'{name}.json'
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    for _ in range(20):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            continue
    tmp.replace(target)


def _click(folder: Path, name: str, seq: int = 1) -> None:
    _post(folder, name, {'id': f'sig-{name}-{seq}', 'reason': f'hud_{name}_button'})


def _watch_token(token: HumanInterruptToken, signal: str) -> Event:
    reached = Event()
    if signal == 'pause':
        token.on_pause_change(lambda paused: reached.set() if paused else None)
    else:
        token.signal.register(reached.set)
    return reached


class _InProcessMailboxPeer:
    """Exercise real AnnotationHost.command/_receive against an offline in-process peer."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.visible = False
        self.seen: list[tuple[str, bool]] = []
        self.rejected: set[str] = set()
        self.hide_reply_override = None
        self.before_reply = None
        self.host = AnnotationHost.__new__(AnnotationHost)
        self.host.mailbox = folder
        self.host.process = SimpleNamespace(poll=lambda: None)
        self.host._lock = Lock()
        self.host.close = self.close
        self.done = Event()
        self.failure: BaseException | None = None
        self.worker = Thread(target=self._serve, daemon=True)
        self.worker.start()

    def close(self) -> None:
        self.done.set()
        self.worker.join(2)
        self.visible = False
        assert not self.worker.is_alive()
        assert self.failure is None, self.failure

    def _serve(self) -> None:
        last = None
        try:
            while not self.done.wait(0.002):
                try:
                    cmd = json.loads((self.folder / 'command.json').read_text(encoding='utf-8'))
                except (PermissionError, FileNotFoundError):
                    continue
                if cmd['id'] == last:
                    continue
                last = cmd['id']
                self.seen.append((cmd['text'], cmd['visible']))
                if cmd['visible'] is False and self.hide_reply_override is not None:
                    reply = self.hide_reply_override(last)
                elif cmd['text'] in self.rejected:
                    reply = {'ok': False, 'id': last, 'error': 'simulated view failure'}
                else:
                    self.visible = bool(cmd['visible'])
                    reply = {'ok': True, 'id': last, 'hud_visible': self.visible}
                if self.before_reply is not None:
                    self.before_reply(cmd)
                _post(self.folder, f'response-{last}', reply)
        except BaseException as exc:
            self.failure = exc


@contextmanager
def _hud_pair(folder: Path):
    peer = _InProcessMailboxPeer(folder)
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    try:
        yield peer, hud
    finally:
        hud.close()
        peer.close()


@pytest.mark.parametrize('signal', ['pause', 'stop'])
@pytest.mark.parametrize('warm', [False, True], ids=['cold', 'handoff'])
def test_signal_after_host_display_before_ack_is_delivered_once_without_premature_activation(tmp_path, signal, warm):
    with _hud_pair(tmp_path) as (peer, hud):
        a, b = HumanInterruptToken(), HumanInterruptToken()
        if warm:
            assert hud.start(a, label='A', required=True)
        reached = _watch_token(b, signal)
        active_before_ack = []

        def between_show_and_reply(cmd):
            if cmd['text'] == 'B':
                assert peer.visible
                active_before_ack.append(hud.is_active_for(b))
                _click(tmp_path, signal, seq=1)
                if signal == 'stop':
                    peer.visible = False

        peer.before_reply = between_show_and_reply
        assert hud.start(b, label='B', required=True)
        assert active_before_ack == [False]
        assert reached.wait(0.6)
        assert not a.is_triggered and not a.is_paused
        if signal == 'pause':
            assert b.is_paused
        else:
            assert b.reason == 'hud_stop_button'


@pytest.mark.parametrize('signal', ['pause', 'stop'])
def test_handled_and_failed_attempt_signals_are_not_replayed_to_next_owner(tmp_path, signal):
    with _hud_pair(tmp_path) as (peer, hud):
        a, failed, c = HumanInterruptToken(), HumanInterruptToken(), HumanInterruptToken()
        a_reached = _watch_token(a, signal)
        c_reached = _watch_token(c, signal)
        assert hud.start(a, label='A', required=True)
        _click(tmp_path, signal, seq=1)
        assert a_reached.wait(0.6)

        peer.rejected.add('FAIL')

        def click_during_failed_start(cmd):
            if cmd['text'] == 'FAIL':
                _click(tmp_path, signal, seq=2)

        peer.before_reply = click_during_failed_start
        with pytest.raises(RuntimeError, match='simulated view failure'):
            hud.start(failed, label='FAIL', required=True)
        assert not failed.is_triggered and not failed.is_paused

        peer.before_reply = None
        assert hud.start(c, label='C', required=True)
        assert not c_reached.wait(0.08)
        assert not c.is_triggered and not c.is_paused

        _click(tmp_path, signal, seq=3)
        assert c_reached.wait(0.6)


def test_stale_watcher_snapshot_cannot_consume_new_owners_stop_signal(tmp_path):
    with _hud_pair(tmp_path) as (peer, hud):
        a, b = HumanInterruptToken(), HumanInterruptToken()
        assert hud.start(a, label='A', required=True)

        entered_stale_read = Event()
        release_stale_read = Event()
        real_read = hud_runtime.read_signal_id_strict
        intercepted = {'done': False}

        def paused_read(path: Path):
            if path.name == 'stop.json' and not intercepted['done']:
                intercepted['done'] = True
                entered_stale_read.set()
                assert release_stale_read.wait(2.0)
            return real_read(path)

        b_stopped = _watch_token(b, 'stop')
        with patch.object(hud_runtime, 'read_signal_id_strict', side_effect=paused_read):
            assert entered_stale_read.wait(0.6)

            def write_stop_and_release_stale_watcher(cmd):
                if cmd['text'] == 'B':
                    _click(tmp_path, 'stop', seq=9)
                    release_stale_read.set()

            peer.before_reply = write_stop_and_release_stale_watcher
            assert hud.start(b, label='B', required=True)
            assert b_stopped.wait(0.6)

        assert not a.is_triggered
        assert b.reason == 'hud_stop_button'


@pytest.mark.parametrize('signal', ['pause', 'stop'])
def test_restart_during_blocked_host_exit_notification_gets_live_unique_watcher(tmp_path, signal):
    gone, blocked, release = Event(), Event(), Event()

    def slow_callback():
        blocked.set()
        release.wait(4.0)

    def make_host(name: str, poll):
        folder = tmp_path / name
        folder.mkdir()
        return SimpleNamespace(
            mailbox=folder,
            process=SimpleNamespace(poll=poll),
            command=lambda p: {'ok': True, 'hud_visible': bool(p['visible'])},
            close=lambda: None,
        )

    old_host = make_host('old', lambda: 1 if gone.is_set() else None)
    new_host = make_host('new', lambda: None)
    hosts = iter([old_host, new_host])
    hud = DesktopOverlayHud(host_factory=lambda: next(hosts))
    a, b = HumanInterruptToken(), HumanInterruptToken()
    a.signal.register(slow_callback)
    b_reached = _watch_token(b, signal)
    try:
        assert hud.start(a, label='A', required=True)
        old_watcher = hud._watcher
        gone.set()
        assert blocked.wait(1.0) and a.reason == 'hud_closed'

        # B must start cleanly on new_host without waiting for A's blocked callback.
        assert hud.start(b, label='B', required=True)
        assert hud._watcher is not None and hud._watcher is not old_watcher
        assert hud._watcher.is_alive()

        release.set()
        _click(new_host.mailbox, signal, seq=1)
        assert b_reached.wait(0.6)
        assert b.is_paused if signal == 'pause' else b.reason == 'hud_stop_button'
    finally:
        release.set()
        hud.close()


def test_retry_after_unreadable_stop_signal_with_blocked_callback_gets_fresh_watcher(tmp_path):
    blocked, release = Event(), Event()

    def slow_guard_callback():
        blocked.set()
        release.wait(4.0)

    host = SimpleNamespace(
        mailbox=tmp_path,
        process=SimpleNamespace(poll=lambda: None),
        command=lambda p: {'ok': True, 'hud_visible': bool(p['visible'])},
        close=lambda: None,
    )
    hud = DesktopOverlayHud(host_factory=lambda: host)
    a, b = HumanInterruptToken(), HumanInterruptToken()
    a.signal.register(slow_guard_callback)
    b_stopped = _watch_token(b, 'stop')
    try:
        assert hud.start(a, label='A', required=True)
        old_watcher = hud._watcher
        (tmp_path / 'stop.json').write_text('{corrupt-json', encoding='utf-8')
        assert blocked.wait(1.0) and a.reason == 'guard_failed'
        assert not hud.is_active_for(a)

        (tmp_path / 'stop.json').unlink()
        assert hud.start(b, label='B', required=True)
        assert hud._watcher is not None and hud._watcher is not old_watcher and hud._watcher.is_alive()

        _click(tmp_path, 'stop', seq=1)
        assert b_stopped.wait(0.6)
        assert b.reason == 'hud_stop_button'
    finally:
        release.set()
        hud.close()


def test_suspended_direct_hud_release_hides_after_failed_takeover_but_never_hides_successful_next_owner(tmp_path):
    with _hud_pair(tmp_path) as (peer, hud):
        mgr = DirectDesktopSessionManager(idle_timeout_sec=0, hud_factory=lambda: hud, enabled=lambda: True)

        # Case 1: B fails -> release() hides A's residual HUD window.
        with mgr.call_scope('owner', 'inspect_region', None, enable_os_hooks=False) as (a, _, _):
            assert hud.is_active_for(a)
        _, _, release_a = mgr.suspend('owner', keep_hud=True)
        assert peer.visible

        b = HumanInterruptToken()
        peer.rejected.add('B')
        try:
            with pytest.raises(RuntimeError, match='simulated view failure'):
                hud.start(b, label='B', required=True)
        finally:
            release_a()
        assert not hud.is_active_for(a) and not hud.is_active_for(b)
        assert not peer.visible

        # Case 2: B fails, then C takes over successfully -> late release() for A must not hide C.
        with mgr.call_scope('owner', 'inspect_region', None, enable_os_hooks=False) as (a2, _, _):
            assert hud.is_active_for(a2)
        _, _, release_a2 = mgr.suspend('owner', keep_hud=True)
        with pytest.raises(RuntimeError, match='simulated view failure'):
            hud.start(HumanInterruptToken(), label='B', required=True)
        c = HumanInterruptToken()
        assert hud.start(c, label='C', required=True)
        assert release_a2() is False
        assert hud.is_active_for(c)
        assert peer.visible


@pytest.mark.parametrize('required', [False, True])
def test_rejected_async_update_allows_original_token_hide_but_blocks_late_hide_after_new_owner(tmp_path, required):
    with _hud_pair(tmp_path) as (peer, hud):
        token = HumanInterruptToken()
        assert hud.start(token, label='A', required=required)
        stopped = _watch_token(token, 'stop')
        peer.rejected.add('bad-update')
        hud.update_status('bad-update', token=token)
        with hud._updates:
            assert hud._updates.wait_for(lambda: not hud._writing and hud._pending is None, 2.0)

        if required:
            assert stopped.wait(0.6) and token.reason == 'guard_failed'
        else:
            assert not token.is_triggered
        assert not hud.is_active_for(token)
        assert peer.visible

        assert hud.hide(token=token) is True
        assert not peer.visible

        # If a new owner takes over before a late hide(token=old), the late hide must be a no-op.
        old_tok, new_tok = HumanInterruptToken(), HumanInterruptToken()
        assert hud.start(old_tok, label='A2', required=required)
        hud.update_status('bad-update', token=old_tok)
        with hud._updates:
            assert hud._updates.wait_for(lambda: not hud._writing and hud._pending is None, 2.0)
        assert hud.start(new_tok, label='B2', required=True)
        assert hud.hide(token=old_tok) is False
        assert hud.is_active_for(new_tok)
        assert peer.visible


@pytest.mark.parametrize(
    ('hide_mode', 'expected_error'),
    [
        ('raised', 'hide boom'),
        ('not_ok', 'hide refused'),
        ('still_visible', 'did not confirm hidden'),
        ('missing_flag', 'did not confirm hidden'),
        ('invalid_type', 'invalid acknowledgement'),
    ],
)
def test_hide_failure_or_invalid_receipt_is_visible_and_retryable(tmp_path, caplog, hide_mode, expected_error):
    state = {'fail_hide': True, 'visible': False}

    def command(payload):
        if payload.get('visible') is False and state['fail_hide']:
            if hide_mode == 'raised':
                raise RuntimeError('hide boom')
            if hide_mode == 'not_ok':
                return {'ok': False, 'error': 'hide refused'}
            if hide_mode == 'still_visible':
                return {'ok': True, 'hud_visible': True}
            if hide_mode == 'missing_flag':
                return {'ok': True}
            return None
        state['visible'] = bool(payload.get('visible'))
        return {'ok': True, 'hud_visible': state['visible']}

    host = SimpleNamespace(mailbox=tmp_path, command=command, close=lambda: None)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    token = HumanInterruptToken()
    try:
        assert hud.start(token, label='A', required=True)
        assert state['visible']
        with caplog.at_level(logging.WARNING, logger='src.computer_use.overlay_hud'):
            assert hud.hide(token=token) is False
        assert not hud.is_active_for(token)
        assert hud.last_hide_error is not None and expected_error in hud.last_hide_error
        assert any(expected_error in record.message for record in caplog.records)
        assert state['visible']

        # Once host recovers, retrying hide with the same token succeeds and clears last_hide_error.
        state['fail_hide'] = False
        assert hud.hide(token=token) is True
        assert hud.last_hide_error is None
        assert not state['visible']
    finally:
        hud.close()
