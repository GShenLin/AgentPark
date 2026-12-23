"""Deterministic offline tests for pre-ack dispatch stop, worker isolation, and failed-start cleanup."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from threading import Event, Lock, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.computer_use import runtime, session_hud
from src.computer_use.human_guard import HumanInterruptToken, HumanOverrideInterrupt
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.desktop_annotations.host import AnnotationHost


def _post(folder: Path, name: str, payload) -> None:
    tmp, target = folder / f'{name}.tmp', folder / f'{name}.json'
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    for _ in range(20):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            continue
    tmp.replace(target)

def _click(folder: Path, kind: str, seq: int = 1) -> None:
    _post(folder, kind, {'id': f'sig-{kind}-{seq}', 'reason': f'hud_{kind}_button'})

def _watch(token: HumanInterruptToken, kind: str) -> Event:
    done = Event()
    (token.on_pause_change(lambda p: done.set() if p else None) if kind == 'pause' else token.signal.register(done.set))
    return done


class _Peer:
    """In-process mailbox peer exercising real AnnotationHost.command/_receive."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.visible = False
        self.seen: list[tuple[str, bool]] = []
        self.rejected: set[str] = set()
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
                if cmd['text'] in self.rejected:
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
def _peer_hud(folder: Path):
    peer = _Peer(folder)
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    try:
        yield peer, hud
    finally:
        hud.close()
        peer.close()


@pytest.mark.parametrize('warm', [False, True], ids=['cold', 'warm'])
@pytest.mark.parametrize('clicked', [False, True], ids=['no-click', 'stop-before-reply'])
def test_dispatch_blocks_service_call_when_stop_published_before_ack(tmp_path, warm, clicked):
    with _peer_hud(tmp_path) as (peer, hud):
        if warm:
            assert hud.start(HumanInterruptToken(), label='previous', required=True)
        mgr = session_hud.DirectDesktopSessionManager(idle_timeout_sec=0, hud_factory=lambda: hud, enabled=lambda: True)
        calls: list[tuple[str, str, bool]] = []
        clicks: list[str] = []
        agent = SimpleNamespace(_computer_use_owner='owner-a')

        def before_reply(cmd):
            if clicked and cmd['text'].endswith('inspect_region') and not clicks:
                assert peer.visible
                _click(tmp_path, 'stop', 1)
                peer.visible = False
                clicks.append(cmd['id'])

        peer.before_reply = before_reply
        svc = SimpleNamespace(
            add_listener=lambda _h: None,
            remove_listener=lambda _h: None,
            call=lambda method, owner, args, cancel, monitor: calls.append((method, owner, cancel.is_set())) or {},
        )
        fake_monitor = SimpleNamespace(start=lambda: True, stop=lambda: None)
        with (
            patch.object(runtime, '_direct_sessions', mgr),
            patch.object(runtime, 'get_service', return_value=svc),
            patch.object(session_hud, 'Win32LowLevelInputMonitor', return_value=fake_monitor),
        ):
            result = json.loads(runtime.dispatch('inspect_region', {}, agent))
            prior_stop, _, release = runtime.suspend_direct_session('owner-a', keep_hud=True)
            release()

        if clicked:
            assert len(clicks) == 1
            assert not calls
            assert result['status'] == 'interrupted_by_user'
            assert result['interrupt_reason'] == 'hud_stop_button'
        else:
            assert calls == [('inspect_region', 'owner-a', False)]
            assert result['status'] == 'success' and prior_stop is None


@pytest.mark.parametrize('kind', ['pause', 'stop'])
def test_baseline_permission_error_rejects_start_without_replaying_failed_attempt_signal(tmp_path, kind):
    with _peer_hud(tmp_path) as (peer, hud):
        a, b, c = HumanInterruptToken(), HumanInterruptToken(), HumanInterruptToken()
        assert hud.start(a, label='A', required=True)
        peer.rejected.add('B')
        peer.before_reply = lambda cmd: _click(tmp_path, kind, 1) if cmd['text'] == 'B' else None
        with pytest.raises(RuntimeError, match='simulated view failure'):
            hud.start(b, label='B', required=True)
        peer.before_reply = None

        caller = current_thread()
        real_read = Path.read_text
        injected = Event()
        c_received = _watch(c, kind)

        def deny_once(path: Path, *args, **kwargs):
            if current_thread() is caller and path == tmp_path / f'{kind}.json' and not injected.is_set():
                injected.set()
                raise PermissionError('sharing violation')
            return real_read(path, *args, **kwargs)

        with patch.object(Path, 'read_text', deny_once):
            with pytest.raises(PermissionError, match='sharing violation'):
                hud.start(c, label='C', required=True)
            assert injected.is_set() and not hud.is_active_for(c)
            assert not c.is_triggered and not c.is_paused
            assert hud.start(c, label='C', required=True)
            assert not c_received.wait(0.12)
            assert not c.is_triggered and not c.is_paused
            _click(tmp_path, kind, 2)
            assert c_received.wait(0.6)


def _wait_until(predicate, *, max_polls: int = 60) -> bool:
    pause = Event()
    for _ in range(max_polls):
        if predicate():
            return True
        pause.wait(0.01)
    return predicate()


@pytest.mark.parametrize('required', [True, False])
@pytest.mark.parametrize('payload', [[], {}, {'id': None}, {'id': ''}, {'id': '   '}, {'id': True}, {'id': ['bad']}])
def test_invalid_stop_payload_contract_in_required_and_optional_modes(tmp_path, required, payload):
    with _peer_hud(tmp_path) as (peer, hud):
        token = HumanInterruptToken()
        stopped = _watch(token, 'stop')
        assert hud.start(token, label='A', required=required)
        _post(tmp_path, 'stop', payload)
        if required:
            assert stopped.wait(0.6)
            assert token.reason == 'guard_failed' and not hud.is_active_for(token)
        else:
            assert _wait_until(lambda: not hud.is_active_for(token))
            assert not token.is_triggered
            (tmp_path / 'stop.json').unlink()
            assert hud.start(token, label='Retry', required=False) and hud.is_active_for(token)


@pytest.mark.parametrize('kind', ['pause', 'stop'])
def test_same_host_handoff_delivers_stop_while_old_button_callback_is_blocked(tmp_path, kind):
    entered, release, b_stopped = Event(), Event(), Event()

    def blocked(*_args):
        entered.set()
        release.wait(5.0)

    host = SimpleNamespace(
        mailbox=tmp_path, process=SimpleNamespace(poll=lambda: None),
        command=lambda p: {'ok': True, 'hud_visible': bool(p['visible'])}, close=lambda: None,
    )
    hud = DesktopOverlayHud(host_factory=lambda: host)
    a, b = HumanInterruptToken(), HumanInterruptToken()
    if kind == 'pause':
        a.on_pause_change(blocked)
    else:
        a.signal.register(blocked)
    b.signal.register(b_stopped.set)
    try:
        assert hud.start(a, label='A', required=True)
        _click(tmp_path, kind, 1)
        assert entered.wait(1.0)
        assert hud.start(b, label='B', required=True)
        _click(tmp_path, 'stop', 2)
        assert b_stopped.wait(0.6)
        assert b.reason == 'hud_stop_button'
    finally:
        release.set()
        hud.close()


def test_same_host_handoff_writes_status_while_old_guard_callback_is_blocked(tmp_path):
    entered, release, b_written = Event(), Event(), Event()

    def blocked():
        entered.set()
        release.wait(5.0)

    def command(p):
        if p['text'] == 'A-fail':
            raise RuntimeError('A failed')
        if p['text'] == 'B-ok':
            b_written.set()
        return {'ok': True, 'hud_visible': bool(p['visible'])}

    host = SimpleNamespace(
        mailbox=tmp_path, process=SimpleNamespace(poll=lambda: None),
        command=command, close=lambda: None,
    )
    hud = DesktopOverlayHud(host_factory=lambda: host)
    a, b = HumanInterruptToken(), HumanInterruptToken()
    a.signal.register(blocked)
    try:
        assert hud.start(a, label='A', required=True)
        hud.update_status('A-fail', token=a)
        assert entered.wait(1.0) and a.reason == 'guard_failed'
        assert hud.start(b, label='B', required=True)
        hud.update_status('B-ok', token=b)
        assert b_written.wait(0.6)
        assert not b.is_triggered
    finally:
        release.set()
        hud.close()


@pytest.mark.parametrize('required', [False, True])
def test_same_host_exit_observed_from_pre_handoff_poll_invalidates_current_b(tmp_path, required):
    caller = current_thread()
    entered, gone, returned, b_stopped = Event(), Event(), Event(), Event()

    def poll():
        if current_thread() is not caller and not entered.is_set():
            entered.set()
            gone.wait(5.0)
            returned.set()
        return 1 if gone.is_set() else None

    host = SimpleNamespace(
        mailbox=tmp_path, process=SimpleNamespace(poll=poll),
        command=lambda p: {'ok': True, 'hud_visible': bool(p['visible'])}, close=lambda: None,
    )
    hud = DesktopOverlayHud(host_factory=lambda: host)
    a, b = HumanInterruptToken(), HumanInterruptToken()
    b.signal.register(b_stopped.set)
    try:
        assert hud.start(a, label='A', required=True)
        assert entered.wait(1.0)
        assert hud.start(b, label='B', required=required) and hud.is_active_for(b)
        gone.set()
        assert returned.wait(1.0)
        if required:
            assert b_stopped.wait(0.6)
        else:
            assert _wait_until(lambda: not hud.is_active_for(b))
        assert not hud.is_active_for(b)
        assert b.reason == ('hud_closed' if required else None) and a.reason is None
    finally:
        gone.set()
        hud.close()


@pytest.mark.parametrize('first', ['hide', 'start'])
def test_late_old_hide_cannot_cancel_start_waiting_on_slow_write(tmp_path, first):
    busy, resume = Event(), Event()
    at_wait = {'hide': Event(), 'start': Event()}
    seen, results = [], {}

    def command(p):
        seen.append((p['text'], p['visible']))
        if p['text'] == 'A-slow':
            busy.set()
            assert resume.wait(5.0)
        return {'ok': True, 'hud_visible': bool(p['visible'])}

    host = SimpleNamespace(mailbox=tmp_path, command=command, close=lambda: None)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    a, b = HumanInterruptToken(), HumanInterruptToken()
    real_wait = hud._updates.wait

    def mark_wait(timeout=None):
        evt = at_wait.get(current_thread().name)
        if evt is not None:
            evt.set()
        return real_wait(timeout)

    def run_op():
        name = current_thread().name
        try:
            results[name] = hud.hide(token=a) if name == 'hide' else hud.start(b, label='B', required=True)
        finally:
            at_wait[name].set()

    order = [first, 'start' if first == 'hide' else 'hide']
    threads = []
    try:
        assert hud.start(a, label='A', required=True)
        hud.update_status('A-slow', token=a)
        assert busy.wait(1.0)
        with patch.object(hud._updates, 'wait', mark_wait):
            for name in order:
                t = Thread(name=name, target=run_op, daemon=True)
                threads.append(t)
                t.start()
                assert at_wait[name].wait(1.0)
            resume.set()
            for t in threads:
                t.join(2.0)
        assert results['start'] is True and results['hide'] is False
        assert hud.is_active_for(b)
        assert seen == [('A', True), ('A-slow', True), ('B', True)]
    finally:
        resume.set()
        hud.close()


def test_direct_session_optional_retry_rejection_and_cold_read_failure_both_hide_residual_hud(tmp_path):
    # Part 1: Rejected idle update + rejected optional retry still hides HUD before manager close.
    mgr_dir = tmp_path / 'mgr'
    mgr_dir.mkdir()
    with _peer_hud(mgr_dir) as (peer, hud):
        mgr = session_hud.DirectDesktopSessionManager(idle_timeout_sec=0, hud_factory=lambda: hud, enabled=lambda: True)
        peer.rejected.add('AgentPark 正在控制桌面 · 等待下一步')
        with mgr.call_scope('owner', 'inspect_region', None, enable_os_hooks=False) as (token, _, _):
            assert hud.is_active_for(token)
        with hud._updates:
            assert hud._updates.wait_for(lambda: not hud._writing and hud._pending is None, 2.0)
        peer.rejected.clear()
        peer.rejected.add('直接控制桌面 · inspect_region')
        with mgr.call_scope('owner', 'inspect_region', None, enable_os_hooks=False) as (same, _, _):
            assert same is token and not hud.is_active_for(same) and not same.is_triggered
        mgr.close('owner')
        assert not peer.visible

    # Part 2: Cold start where host displayed HUD but receipt read raised OSError hides residual window.
    cold_dir = tmp_path / 'cold'
    cold_dir.mkdir()
    with _peer_hud(cold_dir) as (peer, hud):
        b = HumanInterruptToken()
        real_read = Path.read_text
        fault = Event()

        def lose_receipt(path: Path, *args, **kwargs):
            text = real_read(path, *args, **kwargs)
            if path.parent == cold_dir and path.name.startswith('response-') and not fault.is_set():
                assert peer.visible
                fault.set()
                raise OSError('lost display receipt')
            return text

        with patch.object(Path, 'read_text', lose_receipt):
            with pytest.raises(RuntimeError, match='lost display receipt'):
                hud.start(b, label='B', required=True)
        assert fault.is_set() and not hud.is_active_for(b) and not peer.visible
        assert hud.hide() is True
