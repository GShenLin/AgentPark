from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from src.computer_use import overlay_hud_runtime as hud_runtime
from src.computer_use import runtime as cu_runtime
from src.computer_use import session_hud as cu_session_hud
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.service import ComputerUseService
from src.computer_use.session_hud import DirectDesktopSessionManager
from src.desktop_annotations.host import AnnotationHost
from src.runtime_cancellation import register_cancel_callback


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    for _ in range(50):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(0.002)
    tmp.replace(path)


class _FakeProc:
    def __init__(self) -> None: self.returncode: int | None = None
    def poll(self) -> int | None: return self.returncode
    def terminate(self) -> None: self.returncode = 0 if self.returncode is None else self.returncode
    def wait(self, timeout: float | None = None) -> int:
        self.terminate()
        return int(self.returncode or 0)
    def kill(self) -> None: self.returncode = -9


class _MailboxHost:
    """Offline AnnotationHost backed by real command/_receive and a temp mailbox."""

    def __init__(self, mailbox: Path) -> None:
        mailbox.mkdir(parents=True, exist_ok=True)
        self.host = AnnotationHost.__new__(AnnotationHost)
        self.host.mailbox, self.host.process, self.host.displays = mailbox, _FakeProc(), []
        self.host._log_handle, self.host._lock, self.host._closed = None, threading.Lock(), False
        self.visible = self.reject_next = False
        self.commands: list[tuple[str, bool]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name='fake-hud-host', daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        cmd_path, seen = self.host.mailbox / 'command.json', set()
        while not self._stop.is_set() and self.host.process.poll() is None:
            if not cmd_path.exists():
                self._stop.wait(0.002)
                continue
            try:
                cmd = json.loads(cmd_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                self._stop.wait(0.002)
                continue
            req_id = cmd.get('id')
            if not isinstance(req_id, str) or req_id in seen:
                self._stop.wait(0.002)
                continue
            seen.add(req_id)
            self.commands.append((str(cmd.get('text', '')), bool(cmd.get('visible'))))
            self.visible = False if self.reject_next else bool(cmd.get('visible'))
            self.reject_next = False
            if self.host.process.poll() is not None:
                return
            _write_json_atomic(self.host.mailbox / f'response-{req_id}.json', {'id': req_id, 'ok': True, 'hud_visible': self.visible})

    def write_stop(self, sig_id: str) -> None:
        self.visible = False
        _write_json_atomic(self.host.mailbox / 'stop.json', {'id': sig_id})

    def write_pause(self, sig_id: str) -> None: _write_json_atomic(self.host.mailbox / 'pause.json', {'id': sig_id})
    def exit_process(self, code: int = 1) -> None: self.host.process.returncode = code

    def shutdown(self) -> None:
        self._stop.set()
        self.exit_process(0)
        self._thread.join(timeout=1.0)


class _DummyMonitor:
    def __init__(self, _detector, log: list[str] | None = None) -> None:
        self.log = log if log is not None else []

    def start(self) -> bool:
        self.log.append('started')
        return True

    def stop(self) -> None: self.log.append('stopped')


class _RecordBackend:
    def __init__(self) -> None: self.calls: list[str] = []
    def launch(self, app: str) -> None: self.calls.append(app)


def _wire_runtime(monkeypatch, hud: DesktopOverlayHud, monitor_log: list[str] | None = None):
    backend = _RecordBackend()
    mgr = DirectDesktopSessionManager(hud_factory=lambda: hud, enabled=lambda: True, idle_timeout_sec=0)
    monkeypatch.setattr(cu_session_hud, 'Win32LowLevelInputMonitor', lambda det: _DummyMonitor(det, monitor_log))
    monkeypatch.setattr(cu_runtime, '_service', ComputerUseService(backend))
    monkeypatch.setattr(cu_runtime, '_direct_sessions', mgr)
    return mgr, backend


def _call_launch(owner: str, app: str) -> dict[str, Any]:
    return json.loads(cu_runtime.dispatch('launch_app', {'app': app}, SimpleNamespace(_computer_use_owner=owner)))


def _wait_until(pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while not pred() and time.monotonic() < deadline:
        time.sleep(0.005)
    return bool(pred())


@pytest.mark.parametrize('mode', ['call', 'suspend'])
def test_claimed_stop_prevents_sync_fallback_to_resume_pause(tmp_path: Path, monkeypatch, mode: str) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    mgr, backend = _wire_runtime(monkeypatch, hud)
    claimed_stop, release_trigger = threading.Event(), threading.Event()
    orig_trigger = HumanInterruptToken.trigger

    def gated_trigger(self, reason: str, detail: str = ''):
        if reason == 'hud_stop_button':
            claimed_stop.set()
            assert release_trigger.wait(timeout=3.0)
        return orig_trigger(self, reason, detail)

    monkeypatch.setattr(HumanInterruptToken, 'trigger', gated_trigger)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok = mgr._sessions['A'].token
        peer.write_pause('p1')
        assert _wait_until(lambda: tok.is_paused)
        peer.write_pause('p2')
        peer.write_stop('s1')
        assert claimed_stop.wait(timeout=2.0)

        out: dict[str, Any] = {}
        worker = (
            (lambda: out.setdefault('res', _call_launch('A', 'second')))
            if mode == 'call'
            else (lambda: out.setdefault('res', mgr.suspend('A', keep_hud=True)[:2]))
        )
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        time.sleep(0.03)
        assert backend.calls == ['first']
        release_trigger.set()
        t.join(timeout=3.0)
        assert not t.is_alive() and backend.calls == ['first']
        if mode == 'call':
            assert out['res']['status'] == 'interrupted_by_user'
            assert out['res']['interrupt_reason'] == 'hud_stop_button'
        else:
            assert out['res'] == ('hud_stop_button', 'User clicked the desktop HUD Stop button.')
    finally:
        release_trigger.set()
        mgr.close('A', keep_hud=False)
        hud.close()
        peer.shutdown()


def test_late_stale_pause_id_cannot_undo_newer_pause(tmp_path: Path, monkeypatch) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    mgr, backend = _wire_runtime(monkeypatch, hud)
    stale_entered, release_stale = threading.Event(), threading.Event()
    orig_read = hud_runtime.read_signal_id_strict

    def stalling_read(path: Path) -> str | None:
        val = orig_read(path)
        if path.name == 'pause.json' and val == 'p2' and threading.current_thread().name == 'computer-use-hud-stop':
            if not stale_entered.is_set():
                stale_entered.set()
                assert release_stale.wait(timeout=3.0)
        return val

    monkeypatch.setattr(hud_runtime, 'read_signal_id_strict', stalling_read)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok = mgr._sessions['A'].token
        peer.write_pause('p1')
        hud.sync_signals(tok)
        assert tok.is_paused is True
        peer.write_pause('p2')
        assert stale_entered.wait(timeout=2.0)
        hud.sync_signals(tok)
        assert tok.is_paused is False
        peer.write_pause('p3')
        hud.sync_signals(tok)
        assert tok.is_paused is True

        release_stale.set()
        time.sleep(0.03)
        assert tok.is_paused is True

        out: dict[str, Any] = {}
        t = threading.Thread(target=lambda: out.setdefault('res', _call_launch('A', 'second')), daemon=True)
        t.start()
        time.sleep(0.04)
        assert backend.calls == ['first']
        peer.write_pause('p4')
        t.join(timeout=3.0)
        assert not t.is_alive() and out['res']['status'] == 'success' and backend.calls == ['first', 'second']
    finally:
        release_stale.set()
        mgr.close('A', keep_hud=False)
        hud.close()
        peer.shutdown()


@pytest.mark.parametrize('trigger_kind', ['sync_exit', 'watch_exit', 'reject'])
@pytest.mark.parametrize('mode', ['call', 'suspend'])
def test_durable_stop_preserved_across_exit_and_status_rejection(tmp_path: Path, monkeypatch, trigger_kind: str, mode: str) -> None:
    peers: list[_MailboxHost] = []
    hud = DesktopOverlayHud(host_factory=lambda: (peers.append(_MailboxHost(tmp_path / f'm{len(peers)}')) or peers[-1].host))
    mgr, backend = _wire_runtime(monkeypatch, hud)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok, peer = mgr._sessions['A'].token, peers[0]
        if trigger_kind == 'sync_exit':
            hud._workers.retire_watcher_locked()
            peer.write_stop('s-sync-exit')
            peer.exit_process(1)
        elif trigger_kind == 'watch_exit':
            peer.write_stop('s-watch-exit')
            peer.exit_process(1)
            assert _wait_until(lambda: not hud.is_active_for(tok))
        else:
            hud._workers.retire_watcher_locked()
            peer.reject_next = True
            peer.write_stop('s-reject')
            hud.update_status('waiting', token=tok)
            assert _wait_until(lambda: not hud.is_active_for(tok))

        if mode == 'call':
            res = _call_launch('A', 'second')
            assert res['status'] == 'interrupted_by_user' and res['interrupt_reason'] == 'hud_stop_button'
        else:
            assert mgr.suspend('A', keep_hud=True)[:2] == ('hud_stop_button', 'User clicked the desktop HUD Stop button.')
        assert backend.calls == ['first']
    finally:
        mgr.close('A', keep_hud=False)
        hud.close()
        for p in peers:
            p.shutdown()


def test_dead_host_handoff_and_required_mode_precedence(tmp_path: Path) -> None:
    peers: list[_MailboxHost] = []
    hud = DesktopOverlayHud(host_factory=lambda: (peers.append(_MailboxHost(tmp_path / f'm{len(peers)}')) or peers[-1].host))
    tok_a, tok_b, tok_req, tok_clean = (HumanInterruptToken() for _ in range(4))
    try:
        assert hud.start(tok_a, label='A') is True
        hud._workers.retire_watcher_locked()
        peers[0].write_stop('s-dead')
        peers[0].exit_process(1)
        assert hud.start(tok_b, label='B') is True
        hud.sync_signals(tok_a)
        assert tok_a.reason == 'hud_stop_button' and tok_b.reason is None and hud.is_active_for(tok_b)

        assert hud.start(tok_req, label='R', required=True) is True
        hud._workers.retire_watcher_locked()
        peers[1].reject_next = True
        peers[1].write_stop('s-req')
        hud.update_status('ping', token=tok_req)
        assert _wait_until(lambda: tok_req.is_triggered) and tok_req.reason == 'hud_stop_button'

        assert hud.start(tok_clean, label='C', required=True) is True
        peers[1].exit_process(1)
        assert _wait_until(lambda: tok_clean.is_triggered) and tok_clean.reason == 'hud_closed'
    finally:
        hud.close()
        for p in peers:
            p.shutdown()


def test_same_token_warm_restart_and_start_return_reentry(tmp_path: Path, monkeypatch) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    tok_a, tok_b = HumanInterruptToken(), HumanInterruptToken()
    try:
        assert hud.start(tok_a, label='A') is True
        hud._workers.retire_watcher_locked()
        peer.write_pause('p-reenter')
        assert hud.start(tok_a, label='A-again') is True
        assert tok_a.is_paused is True and tok_a.reason is None

        hud._workers.retire_watcher_locked()
        peer.write_stop('s-reenter')
        cmds_before = len(peer.commands)
        assert hud.start(tok_a, label='A-third') is False
        assert tok_a.reason == 'hud_stop_button' and len(peer.commands) == cmds_before
        hud.sync_signals(tok_a)
        assert hud.start(tok_b, label='B') is True and tok_b.reason is None
    finally:
        hud.close()
        peer.shutdown()

    peer2 = _MailboxHost(tmp_path / 'm2')
    hud2 = DesktopOverlayHud(host_factory=lambda: peer2.host)
    mgr, backend = _wire_runtime(monkeypatch, hud2)
    first_returned, release_first = threading.Event(), threading.Event()
    orig_start = hud2.start

    def paused_first_start(*args, **kwargs):
        res = orig_start(*args, **kwargs)
        if not first_returned.is_set():
            first_returned.set()
            assert release_first.wait(timeout=3.0)
        return res

    monkeypatch.setattr(hud2, 'start', paused_first_start)
    try:
        out: dict[str, Any] = {}
        t1 = threading.Thread(target=lambda: out.setdefault('first', _call_launch('A', 'first')), daemon=True)
        t1.start()
        assert first_returned.wait(timeout=2.0)
        hud2._workers.retire_watcher_locked()
        peer2.write_stop('s-before-return')
        second = _call_launch('A', 'second')
        assert second['status'] == 'interrupted_by_user' and second['interrupt_reason'] == 'hud_stop_button'
        release_first.set()
        t1.join(timeout=3.0)
        assert out['first']['status'] == 'interrupted_by_user' and backend.calls == []
    finally:
        release_first.set()
        mgr.close('A', keep_hud=False)
        hud2.close()
        peer2.shutdown()


@pytest.mark.parametrize('observer_mode', ['blocking', 'raising'])
@pytest.mark.parametrize('mode', ['call', 'suspend'])
def test_sync_reader_isolates_external_stop_observers(
    tmp_path: Path, monkeypatch, caplog, observer_mode: str, mode: str
) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    monitor_log: list[str] = []
    mgr, backend = _wire_runtime(monkeypatch, hud, monitor_log=monitor_log)
    release_obs, obs_entered = threading.Event(), threading.Event()
    caplog.set_level(logging.ERROR)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok = mgr._sessions['A'].token

        def observer() -> None:
            obs_entered.set()
            if observer_mode == 'blocking':
                release_obs.wait(timeout=3.0)
            else:
                raise RuntimeError('observer boom')

        register_cancel_callback(tok.signal, observer)
        hud._workers.retire_watcher_locked()
        peer.write_stop('s-obs')

        t0 = time.monotonic()
        if mode == 'call':
            res = _call_launch('A', 'second')
            assert res['status'] == 'interrupted_by_user' and res['interrupt_reason'] == 'hud_stop_button'
        else:
            assert mgr.suspend('A', keep_hud=True)[:2] == ('hud_stop_button', 'User clicked the desktop HUD Stop button.')
        assert (time.monotonic() - t0) < 1.0 and obs_entered.wait(timeout=1.0)
        assert backend.calls == ['first'] and 'stopped' in monitor_log and 'A' not in mgr._sessions
        assert _call_launch('B', 'independent')['status'] == 'success' and backend.calls == ['first', 'independent']
        if observer_mode == 'raising':
            assert _wait_until(lambda: any(r.levelno >= logging.ERROR for r in caplog.records), timeout=1.0)
    finally:
        release_obs.set()
        mgr.close('A', keep_hud=False)
        mgr.close('B', keep_hud=False)
        hud.close()
        peer.shutdown()
