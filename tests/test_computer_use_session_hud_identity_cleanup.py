from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from src.computer_use import runtime as cu_runtime
from src.computer_use import session_hud as cu_session_hud
from src.computer_use.human_guard import HumanInterruptToken, HumanOverrideInterrupt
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
    def __init__(self, mailbox: Path) -> None:
        mailbox.mkdir(parents=True, exist_ok=True)
        self.host = AnnotationHost.__new__(AnnotationHost)
        self.host.mailbox, self.host.process, self.host.displays = mailbox, _FakeProc(), []
        self.host._log_handle, self.host._lock, self.host._closed = None, threading.Lock(), False
        self.visible = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name='fake-session-hud-host', daemon=True)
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
            self.visible = bool(cmd.get('visible'))
            if self.host.process.poll() is not None:
                return
            _write_json_atomic(self.host.mailbox / f'response-{req_id}.json', {'id': req_id, 'ok': True, 'hud_visible': self.visible})

    def write_stop(self, sig_id: str) -> None:
        self.visible = False
        _write_json_atomic(self.host.mailbox / 'stop.json', {'id': sig_id})

    def write_pause(self, sig_id: str) -> None:
        _write_json_atomic(self.host.mailbox / 'pause.json', {'id': sig_id})

    def shutdown(self) -> None:
        self._stop.set()
        self.host.process.returncode = 0
        self._thread.join(timeout=1.0)


class _TrackedMonitor:
    def __init__(self, on_stop=None) -> None:
        self.starts = 0
        self.stops = 0
        self._on_stop = on_stop

    def start(self) -> bool:
        self.starts += 1
        return True

    def stop(self) -> None:
        self.stops += 1
        if callable(self._on_stop):
            self._on_stop()


class _RecordBackend:
    def __init__(self) -> None: self.calls: list[str] = []
    def launch(self, app: str) -> None: self.calls.append(app)


def _wire_runtime(monkeypatch, hud: Any, monitors: list[_TrackedMonitor], *, on_stop=None):
    backend = _RecordBackend()
    mgr = DirectDesktopSessionManager(hud_factory=lambda: hud, enabled=lambda: True, idle_timeout_sec=0)

    def make_monitor(_detector):
        mon = _TrackedMonitor(on_stop=on_stop)
        monitors.append(mon)
        return mon

    monkeypatch.setattr(cu_session_hud, 'Win32LowLevelInputMonitor', make_monitor)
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


@pytest.mark.parametrize('new_owner', ['A', 'B'], ids=['reused_owner', 'different_owner'])
@pytest.mark.parametrize('next_stop', [False, True], ids=['unclicked', 'stopped'])
def test_late_interrupted_unwind_preserves_new_session_and_independent_stop(
    tmp_path: Path, monkeypatch, new_owner: str, next_stop: bool
) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    monitors: list[_TrackedMonitor] = []
    mgr, backend = _wire_runtime(monkeypatch, hud, monitors)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        old_token = mgr._sessions['A'].token
        old_monitor = monitors[0]
        peer.write_pause('p1')
        assert _wait_until(lambda: old_token.is_paused)

        waiting, interrupted, unwind = threading.Event(), threading.Event(), threading.Event()
        orig_wait = old_token.wait_if_paused

        def delayed_wait(*args, **kwargs):
            waiting.set()
            try:
                return orig_wait(*args, **kwargs)
            except HumanOverrideInterrupt:
                interrupted.set()
                assert unwind.wait(timeout=5.0)
                raise

        old_out: list[dict[str, Any]] = []
        t = threading.Thread(target=lambda: old_out.append(_call_launch('A', 'held')), daemon=True)
        monkeypatch.setattr(old_token, 'wait_if_paused', delayed_wait)
        try:
            t.start()
            assert waiting.wait(timeout=2.0)
            peer.write_stop('s-old')
            assert interrupted.wait(timeout=2.0) and old_token.reason == 'hud_stop_button'

            reason, detail, release = cu_runtime.suspend_direct_session('A', keep_hud=True)
            assert reason == 'hud_stop_button' and detail == old_token.detail
            release()

            assert _call_launch(new_owner, 'independent')['status'] == 'success'
            new_token = mgr._sessions[new_owner].token
            new_monitor = monitors[-1]
            assert new_token is not old_token and hud.is_active_for(new_token) and peer.visible
            if next_stop:
                peer.write_stop('s-new')
                assert _wait_until(lambda: new_token.reason == 'hud_stop_button')
        finally:
            unwind.set()
            t.join(timeout=3.0)

        assert not t.is_alive()
        assert old_out[0]['status'] == 'interrupted_by_user'
        assert old_out[0]['interrupt_reason'] == 'hud_stop_button'
        assert old_out[0]['error'] == old_token.detail
        assert old_monitor.stops == 1

        if next_stop:
            after = _call_launch(new_owner, 'after')
            assert after['status'] == 'interrupted_by_user' and after['interrupt_reason'] == 'hud_stop_button'
            assert backend.calls == ['first', 'independent']
            assert new_monitor.stops == 1
        else:
            assert peer.visible and hud.is_active_for(new_token) and new_monitor.stops == 0
            after = _call_launch(new_owner, 'after')
            assert after['status'] == 'success' and backend.calls == ['first', 'independent', 'after']
    finally:
        mgr.close('A', keep_hud=False)
        mgr.close('B', keep_hud=False)
        hud.close()
        peer.shutdown()


class _FaultySyncHud:
    """Minimal offline HUD fake that injects sync_signals failures with or without a confirmed stop."""

    def __init__(self, *, trigger_before_raise: bool) -> None:
        self.trigger_before_raise = trigger_before_raise
        self.fail_sync = False
        self.active_token: HumanInterruptToken | None = None
        self.hides: list[HumanInterruptToken | None] = []
        self.on_hide = None

    def start(self, token: HumanInterruptToken, *, label: str = '', required: bool = False) -> bool:
        self.active_token = token
        return True

    def is_active_for(self, token: HumanInterruptToken) -> bool:
        return self.active_token is token

    def sync_signals(self, token: HumanInterruptToken) -> None:
        if not self.fail_sync:
            return
        if self.trigger_before_raise:
            token.trigger('hud_stop_button', 'User clicked the desktop HUD Stop button.')
        raise RuntimeError('injected sync failure')

    def update_status(self, text: str, *, step: str = '', token: HumanInterruptToken | None = None) -> None:
        return None

    def hide(self, *, token: HumanInterruptToken | None = None) -> bool:
        if callable(self.on_hide):
            self.on_hide()
        self.hides.append(token)
        if token is None or self.active_token is token:
            self.active_token = None
            return True
        return False


@pytest.mark.parametrize('mode', ['call', 'suspend'])
@pytest.mark.parametrize('trigger_before_raise', [True, False], ids=['confirmed_stop', 'unclicked_error'])
def test_manager_sync_exception_preserves_stop_or_propagates_real_error_without_leak(
    monkeypatch, caplog, mode: str, trigger_before_raise: bool
) -> None:
    hud = _FaultySyncHud(trigger_before_raise=trigger_before_raise)
    monitors: list[_TrackedMonitor] = []
    lock_free_checks: list[bool] = []
    mgr_box: list[DirectDesktopSessionManager] = []

    def check_lock_free() -> None:
        acquired = mgr_box[0]._lock.acquire(blocking=False)
        lock_free_checks.append(acquired)
        if acquired:
            mgr_box[0]._lock.release()

    hud.on_hide = check_lock_free
    mgr, backend = _wire_runtime(monkeypatch, hud, monitors, on_stop=check_lock_free)
    mgr_box.append(mgr)
    caplog.set_level(logging.ERROR)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        mon = monitors[0]
        hud.fail_sync = True

        if mode == 'call':
            res = _call_launch('A', 'second')
            if trigger_before_raise:
                assert res['status'] == 'interrupted_by_user'
                assert res['interrupt_reason'] == 'hud_stop_button'
                error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
                assert len(error_records) == 1 and error_records[0].exc_info is not None
            else:
                assert res['status'] == 'exception'
                assert 'injected sync failure' in res['error']
        else:
            if trigger_before_raise:
                reason, detail, _rel = mgr.suspend('A', keep_hud=True)
                assert reason == 'hud_stop_button' and detail == 'User clicked the desktop HUD Stop button.'
                error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
                assert len(error_records) == 1 and error_records[0].exc_info is not None
            else:
                with pytest.raises(RuntimeError, match='injected sync failure'):
                    mgr.suspend('A', keep_hud=True)

        assert backend.calls == ['first']
        assert mon.stops == 1
        assert 'A' not in mgr._sessions
        assert lock_free_checks and all(lock_free_checks)

        hud.fail_sync = False
        assert _call_launch('A', 'recovered')['status'] == 'success'
        assert backend.calls == ['first', 'recovered']
    finally:
        mgr.close('A', keep_hud=False)


def test_stale_triggered_entry_closes_outside_manager_lock(monkeypatch) -> None:
    hud = _FaultySyncHud(trigger_before_raise=False)
    monitors: list[_TrackedMonitor] = []
    lock_free_checks: list[bool] = []
    mgr_box: list[DirectDesktopSessionManager] = []

    def check_lock_free() -> None:
        acquired = mgr_box[0]._lock.acquire(blocking=False)
        lock_free_checks.append(acquired)
        if acquired:
            mgr_box[0]._lock.release()

    hud.on_hide = check_lock_free
    mgr, backend = _wire_runtime(monkeypatch, hud, monitors, on_stop=check_lock_free)
    mgr_box.append(mgr)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok = mgr._sessions['A'].token
        tok.trigger('hud_stop_button', 'User clicked the desktop HUD Stop button.')
        res = _call_launch('A', 'second')
        assert res['status'] == 'interrupted_by_user' and res['interrupt_reason'] == 'hud_stop_button'
        assert backend.calls == ['first'] and monitors[0].stops == 1
        assert 'A' not in mgr._sessions and lock_free_checks and all(lock_free_checks)
    finally:
        mgr.close('A', keep_hud=False)


@pytest.mark.parametrize('observer_mode', ['blocks', 'raises'])
@pytest.mark.parametrize('mode', ['call', 'suspend'])
def test_integrated_sync_observer_failure_keeps_stop_and_cleans_up_monitor(
    tmp_path: Path, monkeypatch, caplog, observer_mode: str, mode: str
) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    monitors: list[_TrackedMonitor] = []
    mgr, backend = _wire_runtime(monkeypatch, hud, monitors)
    entered, release_obs = threading.Event(), threading.Event()
    caplog.set_level(logging.ERROR)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok = mgr._sessions['A'].token
        mon = monitors[0]

        def observer() -> None:
            entered.set()
            if observer_mode == 'blocks':
                release_obs.wait(timeout=3.0)
            else:
                raise RuntimeError('external callback boom')

        register_cancel_callback(tok.signal, observer)
        hud._workers.retire_watcher_locked()
        peer.write_stop('s-int')

        if mode == 'call':
            res = _call_launch('A', 'second')
            assert res['status'] == 'interrupted_by_user' and res['interrupt_reason'] == 'hud_stop_button'
        else:
            reason, detail, _rel = mgr.suspend('A', keep_hud=True)
            assert reason == 'hud_stop_button' and detail == tok.detail

        assert entered.wait(timeout=1.0) and mon.stops == 1 and 'A' not in mgr._sessions
        assert _call_launch('A', 'fresh')['status'] == 'success'
        assert backend.calls == ['first', 'fresh']
        if observer_mode == 'raises':
            assert _wait_until(lambda: len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1)
    finally:
        release_obs.set()
        mgr.close('A', keep_hud=False)
        hud.close()
        peer.shutdown()


def test_late_release_from_prior_same_owner_session_does_not_hide_new_session(tmp_path: Path, monkeypatch) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    monitors: list[_TrackedMonitor] = []
    mgr, backend = _wire_runtime(monkeypatch, hud, monitors)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        reason, _detail, late_release = cu_runtime.suspend_direct_session('A', keep_hud=True)
        assert reason is None and monitors[0].stops == 1
        assert _call_launch('A', 'second')['status'] == 'success'
        new_tok = mgr._sessions['A'].token
        assert late_release() is False
        assert peer.visible and hud.is_active_for(new_tok) and monitors[1].stops == 0
        assert _call_launch('A', 'third')['status'] == 'success' and backend.calls == ['first', 'second', 'third']
    finally:
        mgr.close('A', keep_hud=False)
        hud.close()
        peer.shutdown()
