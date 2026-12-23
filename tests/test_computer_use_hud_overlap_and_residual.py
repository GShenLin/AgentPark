"""Deterministic offline regressions for overlapping HUD starts, transient signal errors, and residual cleanup."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from pathlib import Path
from threading import Event, Lock, Thread, current_thread
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.computer_use import runtime, session_hud
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.service import ComputerUseService
from src.desktop_annotations.host import AnnotationHost


def _atomic_write_json(folder: Path, stem: str, payload: object) -> None:
    tmp, target = folder / f'{stem}.tmp', folder / f'{stem}.json'
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    for _ in range(20):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            time.sleep(0.005)
    tmp.replace(target)


def _click_signal(folder: Path, kind: str, seq: int) -> None:
    _atomic_write_json(folder, kind, {'id': f'sig-{kind}-{seq}', 'reason': f'hud_{kind}_button'})


class _MailboxPeer:
    """Offline mailbox peer speaking the real AnnotationHost command/_receive protocol."""

    def __init__(self, mailbox: Path) -> None:
        self.mailbox, self.visible = mailbox, False
        self.seen: list[tuple[str, bool]] = []
        self.rejected: set[str] = set()
        self.before_reply = None
        self._stop = Event()
        self._thread = Thread(target=self._loop, name='test-hud-mailbox-peer', daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        cmd_path = self.mailbox / 'command.json'
        while not self._stop.is_set():
            if not cmd_path.exists():
                self._stop.wait(0.002)
                continue
            try:
                cmd = json.loads(cmd_path.read_text(encoding='utf-8'))
                cmd_path.unlink(missing_ok=True)
            except OSError:
                self._stop.wait(0.002)
                continue
            text, vis = str(cmd.get('text', '')), bool(cmd.get('visible', False))
            self.seen.append((text, vis))
            rejected = text in self.rejected
            if not rejected:
                self.visible = vis
            reply = {'id': cmd['id'], 'ok': False, 'error': 'simulated view failure'} if rejected else {'id': cmd['id'], 'ok': True, 'hud_visible': self.visible}
            if callable(self.before_reply):
                self.before_reply(cmd)
            _atomic_write_json(self.mailbox, f"response-{cmd['id']}", reply)


@contextmanager
def _mailbox_hud(folder: Path):
    peer = _MailboxPeer(folder)
    peer.start()
    host = AnnotationHost.__new__(AnnotationHost)
    host.mailbox, host.displays, host._lock = folder, [], Lock()
    host.process = SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda timeout=None: 0, kill=lambda: None)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    try:
        yield peer, hud
    finally:
        hud.close()
        peer.stop()


@contextmanager
def _dispatch_rig(folder: Path):
    calls, seq = [], [0]
    with _mailbox_hud(folder) as (peer, hud):
        mgr = session_hud.DirectDesktopSessionManager(idle_timeout_sec=0, hud_factory=lambda: hud, enabled=lambda: True)
        service = ComputerUseService(backend=SimpleNamespace(launch=lambda app: calls.append(app) or {'launched': app}))
        fake_monitor = SimpleNamespace(start=lambda: True, stop=lambda: None)

        def dispatch(app: str, owner: str = 'A') -> dict:
            return json.loads(runtime.dispatch('launch_app', {'app': app}, SimpleNamespace(_computer_use_owner=owner)))

        def wait_idle() -> None:
            with hud._updates:
                assert hud._updates.wait_for(lambda: not hud._writing and hud._pending is None, timeout=2.0)

        def trigger_stop() -> None:
            seq[0] += 1
            _click_signal(folder, 'stop', seq[0])
            peer.visible = False

        with (
            patch.object(runtime, '_direct_sessions', mgr),
            patch.object(runtime, 'get_service', return_value=service),
            patch.object(session_hud, 'Win32LowLevelInputMonitor', return_value=fake_monitor),
        ):
            try:
                yield SimpleNamespace(peer=peer, hud=hud, mgr=mgr, calls=calls, dispatch=dispatch, wait_idle=wait_idle, stop=trigger_stop)
            finally:
                for owner in list(mgr._sessions):
                    mgr.close(owner)


@pytest.mark.parametrize('second_owner', ['A', 'B'])
@pytest.mark.parametrize('when', ['before_reply', 'after_reply'])
@pytest.mark.parametrize('clicked', [False, True], ids=['control', 'stop'])
def test_overlapping_start_preserves_first_stop_and_isolates_second_owner(tmp_path, second_owner, when, clicked):
    with _dispatch_rig(tmp_path) as rig:
        shown, held, release, second_waiting = Event(), Event(), Event(), Event()
        replies, real_read, real_wait = {}, Path.read_text, rig.hud._updates.wait
        first = Thread(target=lambda: replies.__setitem__('first', rig.dispatch('first', 'A')), daemon=True)
        second = Thread(target=lambda: replies.__setitem__('second', rig.dispatch('second', second_owner)), daemon=True)

        def before_reply(cmd: dict) -> None:
            if not cmd['visible'] or shown.is_set():
                return
            if clicked:
                rig.stop()
            shown.set()
            if when == 'before_reply':
                held.set()
                assert release.wait(5.0)

        def at_read(path: Path, *args, **kwargs):
            try:
                return real_read(path, *args, **kwargs)
            finally:
                if when == 'after_reply' and current_thread() is first and shown.is_set() and path == tmp_path / 'stop.json' and not held.is_set():
                    held.set()
                    assert release.wait(5.0)

        def at_wait(timeout=None):
            if current_thread() is second:
                second_waiting.set()
            return real_wait(timeout)

        rig.peer.before_reply = before_reply
        with patch.object(Path, 'read_text', at_read), patch.object(rig.hud._updates, 'wait', at_wait):
            try:
                first.start()
                assert held.wait(2.0)
                assert rig.hud.is_active_for(rig.mgr._sessions['A'].token) is (when == 'after_reply')
                second.start()
                assert second_waiting.wait(2.0)
            finally:
                release.set()
                first.join(3.0)
                if second.ident:
                    second.join(3.0)
        assert not first.is_alive() and not second.is_alive()
        if clicked:
            assert 'first' not in rig.calls and replies['first'].get('interrupt_reason') == 'hud_stop_button'
            if second_owner == 'A':
                assert 'second' not in rig.calls
            else:
                assert replies['second'].get('interrupt_reason') != 'hud_stop_button' and 'second' in rig.calls
        else:
            assert sorted(rig.calls) == ['first', 'second']


@pytest.mark.parametrize('kind', ['stop', 'pause'])
def test_handoff_progresses_while_old_start_notification_callback_blocks(tmp_path, kind):
    held, allow, b_done, b_stopped = Event(), Event(), Event(), Event()
    with _mailbox_hud(tmp_path) as (peer, hud):
        a, b = HumanInterruptToken(), HumanInterruptToken()
        b.signal.register(b_stopped.set)

        def block_cb(*_args) -> None:
            held.set()
            assert allow.wait(5.0)

        (a.signal.register if kind == 'stop' else a.on_pause_change)(block_cb)

        def before_reply(cmd: dict) -> None:
            if cmd['text'] == 'first':
                _click_signal(tmp_path, kind, 1)
                if kind == 'stop':
                    peer.visible = False

        peer.before_reply = before_reply
        t_a = Thread(target=lambda: hud.start(a, label='first', required=True), daemon=True)
        t_b = Thread(target=lambda: (hud.start(b, label='second', required=True), b_done.set()), daemon=True)
        try:
            t_a.start()
            assert held.wait(2.0) and (a.is_triggered if kind == 'stop' else a.is_paused)
            t_b.start()
            assert b_done.wait(1.5) and hud.is_active_for(b)
            _click_signal(tmp_path, 'stop', 2)
            assert b_stopped.wait(1.5) and b.reason == 'hud_stop_button'
        finally:
            allow.set()
            t_a.join(2.0)
            if t_b.ident:
                t_b.join(2.0)
        assert not t_a.is_alive() and not t_b.is_alive()


@pytest.mark.parametrize('when', ['during_show', 'after_idle'])
def test_single_transient_permission_error_on_active_stop_still_delivers_stop(tmp_path, when):
    with _dispatch_rig(tmp_path) as rig:
        stop_path = tmp_path / 'stop.json'
        active_token = None
        if when == 'after_idle':
            assert rig.dispatch('first')['status'] == 'success'
            rig.wait_idle()
            active_token = rig.mgr._sessions['A'].token
        denied, written, delivered, real_read = Event(), Event(), Event(), Path.read_text

        def deny_once(path: Path, *args, **kwargs):
            content = real_read(path, *args, **kwargs)
            if path == stop_path and not denied.is_set():
                denied.set()
                raise PermissionError(13, 'transient sharing violation', str(path))
            return content

        def on_show(cmd: dict) -> None:
            if cmd['visible'] and not written.is_set():
                rig.stop()
                written.set()

        with patch.object(Path, 'read_text', deny_once):
            if active_token is not None:
                active_token.signal.register(delivered.set)
                rig.stop()
                written.set()
                assert denied.wait(1.0) and delivered.wait(0.8)
            else:
                rig.peer.before_reply = on_show
            result = rig.dispatch('after_stop')
        assert written.is_set() and denied.is_set()
        assert 'after_stop' not in rig.calls and result.get('interrupt_reason') == 'hud_stop_button'


@pytest.mark.parametrize('required', [False, True])
@pytest.mark.parametrize('when', ['during_show', 'after_idle'])
def test_sustained_permission_error_on_active_stop_fails_safely_and_recovers(tmp_path, required, when):
    with _mailbox_hud(tmp_path) as (peer, hud):
        token, stop_path, real_read = HumanInterruptToken(), tmp_path / 'stop.json', Path.read_text
        blocked, fail_active = Event(), Event()

        def deny_always(path: Path, *args, **kwargs):
            if path == stop_path and fail_active.is_set():
                blocked.set()
                raise PermissionError(13, 'persistent sharing denial', str(path))
            return real_read(path, *args, **kwargs)

        def during_show(cmd: dict) -> None:
            if cmd['visible']:
                _click_signal(tmp_path, 'stop', 1)
                fail_active.set()

        with patch.object(Path, 'read_text', deny_always):
            if when == 'during_show':
                peer.before_reply = during_show
                attached = hud.start(token, label='A', required=required)
                assert blocked.is_set() and not attached and not hud.is_active_for(token) and not peer.visible
            else:
                assert hud.start(token, label='A', required=required)
                guard_hit = Event()
                token.signal.register(guard_hit.set)
                _click_signal(tmp_path, 'stop', 1)
                fail_active.set()
                assert blocked.wait(1.0)
                if required:
                    assert guard_hit.wait(1.0)
                else:
                    with hud._updates:
                        assert hud._updates.wait_for(lambda: not hud._visible, timeout=1.0)
                assert not hud.is_active_for(token)
        if required:
            assert token.reason == 'guard_failed'
        else:
            assert not token.is_triggered
            peer.before_reply = None
            fail_active.clear()
            retry = HumanInterruptToken()
            assert hud.start(retry, label='retry', required=False) and hud.is_active_for(retry)


@pytest.mark.parametrize('fault', ['retry_ok', 'reject_command', 'deny_stop', 'deny_pause', 'bad_stop'])
def test_rejected_idle_update_then_retry_failure_cleans_residual_hud(tmp_path, fault):
    with _dispatch_rig(tmp_path) as rig:
        rig.peer.rejected.add('AgentPark 正在控制桌面 · 等待下一步')
        assert rig.dispatch('first')['status'] == 'success'
        rig.wait_idle()
        token = rig.mgr._sessions['A'].token
        assert not rig.hud.is_active_for(token) and not token.is_triggered and rig.peer.visible
        rig.peer.rejected.clear()
        if fault == 'reject_command':
            rig.peer.rejected.add('直接控制桌面 · launch_app')
        elif fault == 'bad_stop':
            _atomic_write_json(tmp_path, 'stop', {'id': None})
        injected, caller, real_read = Event(), current_thread(), Path.read_text

        def deny_baseline(path: Path, *args, **kwargs):
            if fault.startswith('deny_') and current_thread() is caller and not injected.is_set() and path == tmp_path / f'{fault[5:]}.json':
                injected.set()
                raise PermissionError('baseline access denied')
            return real_read(path, *args, **kwargs)

        with patch.object(Path, 'read_text', deny_baseline):
            reply = rig.dispatch('second')
        assert injected.is_set() is fault.startswith('deny_')
        rig.wait_idle()
        rig.mgr.close('A')
        rig.wait_idle()
        assert reply['status'] == 'success' and not token.is_triggered and not rig.peer.visible


@pytest.mark.parametrize('required', [False, True])
@pytest.mark.parametrize('kind', ['stop', 'pause'])
def test_warm_baseline_failure_preserves_primary_error_and_hide_failure_for_retry(tmp_path, required, kind):
    with _mailbox_hud(tmp_path) as (peer, hud):
        a, b, c = HumanInterruptToken(), HumanInterruptToken(), HumanInterruptToken()
        assert hud.start(a, label='A', required=True)
        peer.rejected.add('')
        caller, real_read, injected = current_thread(), Path.read_text, Event()

        def deny_once(path: Path, *args, **kwargs):
            if current_thread() is caller and path == tmp_path / f'{kind}.json' and not injected.is_set():
                injected.set()
                raise PermissionError('baseline unreadable')
            return real_read(path, *args, **kwargs)

        with patch.object(Path, 'read_text', deny_once):
            if required:
                with pytest.raises(PermissionError, match='baseline unreadable'):
                    hud.start(b, label='B', required=True)
            else:
                assert hud.start(b, label='B', required=False) is False
        assert injected.is_set() and not hud.is_active_for(b) and not b.is_triggered
        assert hud.last_hide_error and ('', False) in peer.seen
        peer.rejected.clear()
        assert hud.hide() and not peer.visible
        assert hud.start(c, label='C', required=True)
        assert not hud.hide(token=a) and not hud.hide(token=b) and hud.is_active_for(c) and peer.visible


@pytest.mark.parametrize('required', [False, True])
def test_initial_corrupt_stop_signal_hides_hud_and_returns_false(tmp_path, required):
    with _mailbox_hud(tmp_path) as (peer, hud):
        token = HumanInterruptToken()
        peer.before_reply = lambda cmd: _atomic_write_json(tmp_path, 'stop', {'id': False}) if cmd['visible'] else None
        attached = hud.start(token, label='initial', required=required)
        assert not attached and not hud.is_active_for(token) and not peer.visible
        if required:
            assert token.reason == 'guard_failed'
        else:
            assert not token.is_triggered


@pytest.mark.parametrize('foreign', [False, True])
def test_replacing_exited_host_surfaces_close_failure_without_deleting_foreign_file(tmp_path, foreign, caplog):
    exited, old_dir, new_dir = Event(), tmp_path / 'old', tmp_path / 'new'
    old_dir.mkdir(); new_dir.mkdir()
    accept = lambda payload: {'ok': True, 'hud_visible': payload['visible']}
    old_host = AnnotationHost.__new__(AnnotationHost)
    old_host.mailbox, old_host.command = old_dir, accept
    old_host.process = SimpleNamespace(poll=lambda: 1 if exited.is_set() else None)
    hosts = iter([old_host, SimpleNamespace(mailbox=new_dir, command=accept, close=lambda: None)])
    hud = DesktopOverlayHud(host_factory=lambda: next(hosts))
    try:
        assert hud.start(HumanInterruptToken(), label='old', required=True)
        (old_dir / 'command.json').write_text('{}', encoding='utf-8')
        if foreign:
            (old_dir / 'foreign.txt').write_text('keep', encoding='utf-8')
        exited.set()
        with caplog.at_level(logging.WARNING):
            assert hud.start(HumanInterruptToken(), label='new', required=True)
        assert not (old_dir / 'command.json').exists()
        if foreign:
            assert (old_dir / 'foreign.txt').read_text(encoding='utf-8') == 'keep' and caplog.records
        else:
            assert not old_dir.exists() and not caplog.records
    finally:
        hud.close()
