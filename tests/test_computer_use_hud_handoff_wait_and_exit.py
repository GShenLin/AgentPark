from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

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
    def __init__(self, mailbox: Path, *, before_reply=None) -> None:
        mailbox.mkdir(parents=True, exist_ok=True)
        self.host = AnnotationHost.__new__(AnnotationHost)
        self.host.mailbox, self.host.process, self.host.displays = mailbox, _FakeProc(), []
        self.host._log_handle, self.host._lock, self.host._closed = None, threading.Lock(), False
        self.before_reply, self.visible, self.commands = before_reply, False, []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name='fake-handoff-host', daemon=True)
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
            self.visible = bool(cmd.get('visible'))
            reply = {'id': req_id, 'ok': True, 'hud_visible': self.visible}
            if callable(self.before_reply):
                self.before_reply(cmd)
            if self.host.process.poll() is not None:
                return
            _write_json_atomic(self.host.mailbox / f'response-{req_id}.json', reply)

    def write_stop(self, sig_id: str) -> None:
        self.visible = False
        _write_json_atomic(self.host.mailbox / 'stop.json', {'id': sig_id, 'reason': 'hud_stop_button'})

    def write_pause(self, sig_id: str) -> None:
        _write_json_atomic(self.host.mailbox / 'pause.json', {'id': sig_id, 'reason': 'hud_pause_button'})

    def exit_process(self, code: int = 1) -> None: self.host.process.returncode = code

    def shutdown(self) -> None:
        self._stop.set()
        self.exit_process(0)
        self._thread.join(timeout=1.0)


class _DummyMonitor:
    def __init__(self, _detector) -> None: pass
    def start(self) -> bool: return True
    def stop(self) -> None: pass


class _RecordBackend:
    def __init__(self) -> None: self.calls: list[str] = []
    def launch(self, app: str) -> None: self.calls.append(app)


def _wire_runtime(monkeypatch, hud: DesktopOverlayHud):
    backend = _RecordBackend()
    mgr = DirectDesktopSessionManager(hud_factory=lambda: hud, enabled=lambda: True, idle_timeout_sec=0)
    monkeypatch.setattr(cu_session_hud, 'Win32LowLevelInputMonitor', _DummyMonitor)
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


@pytest.mark.parametrize('kind', ['stop', 'pause'])
def test_old_owner_signals_deliver_while_next_owner_waits_on_slow_reply(tmp_path: Path, monkeypatch, kind: str) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    mgr, backend = _wire_runtime(monkeypatch, hud)
    shown, release_ack, b_waiting = threading.Event(), threading.Event(), threading.Event()
    b_out: list[dict[str, Any]] = []
    b_thread = threading.Thread(target=lambda: b_out.append(_call_launch('B', 'independent')), daemon=True)
    orig_wait = hud._updates.wait

    def on_reply(cmd: dict[str, Any]) -> None:
        if cmd.get('text') == 'A-slow':
            shown.set()
            assert release_ack.wait(timeout=4.0)

    def mark_wait(timeout=None):
        if threading.current_thread() is b_thread:
            b_waiting.set()
        return orig_wait(timeout)

    peer.before_reply = on_reply
    monkeypatch.setattr(hud._updates, 'wait', mark_wait)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok_a = mgr._sessions['A'].token
        hud.update_status('A-slow', token=tok_a)
        assert shown.wait(timeout=2.0)
        b_thread.start()
        assert b_waiting.wait(timeout=2.0)

        if kind == 'stop':
            peer.write_stop('s-slow')
            assert _wait_until(lambda: tok_a.reason == 'hud_stop_button', timeout=0.6)
        else:
            peer.write_pause('p-slow')
            assert _wait_until(lambda: tok_a.is_paused, timeout=0.6)

        release_ack.set()
        b_thread.join(timeout=3.0)
        assert not b_thread.is_alive() and b_out[0]['status'] == 'success'
        tok_b = mgr._sessions['B'].token
        assert hud.is_active_for(tok_b) and tok_b.reason is None and not tok_b.is_paused
        assert backend.calls == ['first', 'independent']
    finally:
        release_ack.set()
        if b_thread.ident: b_thread.join(timeout=2.0)
        mgr.close('A', keep_hud=False)
        mgr.close('B', keep_hud=False)
        hud.close()
        peer.shutdown()


@pytest.mark.parametrize('stopped', [False, True], ids=['no_click', 'stop'])
def test_suspend_settles_old_owner_stop_before_slow_reply_while_b_waits(tmp_path: Path, monkeypatch, stopped: bool) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    mgr, backend = _wire_runtime(monkeypatch, hud)
    shown, release_ack, b_waiting = threading.Event(), threading.Event(), threading.Event()
    b_out: list[dict[str, Any]] = []
    b_thread = threading.Thread(target=lambda: b_out.append(_call_launch('B', 'independent')), daemon=True)
    orig_wait = hud._updates.wait

    def on_reply(cmd: dict[str, Any]) -> None:
        if cmd.get('text') == 'A-slow':
            shown.set()
            assert release_ack.wait(timeout=4.0)

    def mark_wait(timeout=None):
        if threading.current_thread() is b_thread:
            b_waiting.set()
        return orig_wait(timeout)

    peer.before_reply = on_reply
    monkeypatch.setattr(hud._updates, 'wait', mark_wait)
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok_a = mgr._sessions['A'].token
        hud.update_status('A-slow', token=tok_a)
        assert shown.wait(timeout=2.0)
        b_thread.start()
        assert b_waiting.wait(timeout=2.0)

        if stopped:
            peer.write_stop('s-susp')
        susp_out: list[tuple[Any, ...]] = []
        t_susp = threading.Thread(target=lambda: susp_out.append(cu_runtime.suspend_direct_session('A', keep_hud=True)), daemon=True)
        t_susp.start()
        t_susp.join(timeout=0.6)
        assert not t_susp.is_alive() and len(susp_out) == 1
        release_ack.set()
        b_thread.join(timeout=3.0)
        assert not b_thread.is_alive() and b_out[0]['status'] == 'success'

        reason, detail, release = susp_out[0]
        receiver = HumanInterruptToken()
        try:
            if reason:
                receiver.trigger(reason, detail)
            else:
                assert hud.start(receiver, label='receiver', required=True)
            if stopped:
                assert reason == tok_a.reason == receiver.reason == 'hud_stop_button'
                assert detail and detail == tok_a.detail and not hud.is_active_for(receiver)
            else:
                assert reason is None and tok_a.reason is None and hud.is_active_for(receiver)
        finally:
            release()
    finally:
        release_ack.set()
        if b_thread.ident: b_thread.join(timeout=2.0)
        mgr.close('A', keep_hud=False)
        mgr.close('B', keep_hud=False)
        hud.close()
        peer.shutdown()


@pytest.mark.parametrize('required', [False, True], ids=['optional', 'required'])
@pytest.mark.parametrize('press', [False, True], ids=['control', 'stop'])
def test_old_stop_preserved_when_next_owner_pause_baseline_denied(tmp_path: Path, monkeypatch, required: bool, press: bool) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    mgr, backend = _wire_runtime(monkeypatch, hud)
    caller, orig_read = threading.current_thread(), Path.read_text
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok_a = mgr._sessions['A'].token
        hud._workers.retire_watcher_locked()
        if press:
            peer.write_stop('s-fault')

        def deny_pause(path: Path, *args, **kwargs):
            if threading.current_thread() is caller and path == peer.host.mailbox / 'pause.json':
                raise PermissionError('pause busy')
            return orig_read(path, *args, **kwargs)

        tok_b = HumanInterruptToken()
        monkeypatch.setattr(Path, 'read_text', deny_pause)
        if required:
            with pytest.raises(PermissionError):
                hud.start(tok_b, label='B', required=True)
        else:
            assert hud.start(tok_b, label='B', required=False) is False
        monkeypatch.setattr(Path, 'read_text', orig_read)

        res = _call_launch('A', 'resume_a')
        assert not tok_b.is_triggered and not tok_b.is_paused
        if press:
            assert res['status'] == 'interrupted_by_user' and res['interrupt_reason'] == 'hud_stop_button'
            assert tok_a.reason == 'hud_stop_button' and backend.calls == ['first']
        else:
            assert res['status'] == 'success' and tok_a.reason is None and backend.calls == ['first', 'resume_a']
    finally:
        mgr.close('A', keep_hud=False)
        hud.close()
        peer.shutdown()


@pytest.mark.parametrize('warm', [False, True], ids=['cold', 'warm'])
@pytest.mark.parametrize('kind', ['none', 'late_stop', 'pause'])
def test_host_exit_between_initial_drain_reads_preserves_stop_and_required_exit(
    tmp_path: Path, monkeypatch, warm: bool, kind: str
) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    old = HumanInterruptToken()
    caller, orig_read = threading.current_thread(), Path.read_text
    shown, gone = threading.Event(), threading.Event()
    try:
        if warm:
            assert hud.start(old, label='old', required=True)
        watcher = hud._watcher

        def on_display(cmd: dict[str, Any]) -> None:
            if cmd.get('visible') and not shown.is_set():
                shown.set()
                if kind == 'pause':
                    peer.write_pause('p-init')

        def on_read(path: Path, *args, **kwargs):
            if threading.current_thread() is caller and shown.is_set() and not gone.is_set() and path == peer.host.mailbox / 'pause.json':
                if kind == 'late_stop':
                    peer.write_stop('s-late')
                try:
                    return orig_read(path, *args, **kwargs)
                finally:
                    gone.set()
                    peer.exit_process(1)
                    if watcher is not None:
                        watcher.join(0.5)
            return orig_read(path, *args, **kwargs)

        peer.before_reply = on_display
        monkeypatch.setattr(Path, 'read_text', on_read)
        tok = HumanInterruptToken()
        pause_events: list[bool] = []
        tok.on_pause_change(pause_events.append)
        assert hud.start(tok, label='A', required=True) is False
        assert not hud.is_active_for(tok) and not old.is_triggered
        assert tok.reason == ('hud_stop_button' if kind == 'late_stop' else 'hud_closed')
        if kind == 'pause':
            assert True in pause_events
    finally:
        hud.close()
        peer.shutdown()


@pytest.mark.parametrize('slow_cb', [False, True], ids=['normal_cb', 'slow_cb'])
def test_stopped_owner_queued_behind_slow_b_returns_without_waiting_for_b(tmp_path: Path, monkeypatch, slow_cb: bool) -> None:
    peer = _MailboxHost(tmp_path / 'm1')
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    mgr, backend = _wire_runtime(monkeypatch, hud)
    claim, publish, observing, allow_cb = (threading.Event() for _ in range(4))
    b_shown, allow_b, a_waiting, a_done = (threading.Event() for _ in range(4))
    results: dict[str, Any] = {}
    orig_wait = hud._updates.wait
    try:
        assert _call_launch('A', 'first')['status'] == 'success'
        tok_a = mgr._sessions['A'].token
        orig_trigger = tok_a.trigger

        def on_show(cmd: dict[str, Any]) -> None:
            if cmd.get('visible') and not b_shown.is_set():
                b_shown.set()
                assert allow_b.wait(timeout=4.0)

        def on_trigger(reason: str, *args, **kwargs):
            if reason == 'hud_stop_button':
                claim.set()
                assert publish.wait(timeout=4.0)
            return orig_trigger(reason, *args, **kwargs)

        def observer() -> None:
            observing.set()
            if slow_cb:
                allow_cb.wait(timeout=4.0)

        def run_a() -> None:
            results['A'] = _call_launch('A', 'resume_a')
            a_done.set()

        t_a = threading.Thread(target=run_a, daemon=True)
        t_b = threading.Thread(target=lambda: results.update(B=_call_launch('B', 'independent')), daemon=True)

        def mark_wait(timeout=None):
            if threading.current_thread() is t_a:
                a_waiting.set()
            return orig_wait(timeout)

        register_cancel_callback(tok_a.signal, observer)
        peer.before_reply = on_show
        monkeypatch.setattr(tok_a, 'trigger', on_trigger)
        monkeypatch.setattr(hud._updates, 'wait', mark_wait)

        peer.write_stop('s-wait')
        assert claim.wait(timeout=2.0)
        t_b.start()
        assert b_shown.wait(timeout=2.0)
        t_a.start()
        assert a_waiting.wait(timeout=1.0) and not a_done.is_set()
        publish.set()
        assert observing.wait(timeout=1.0) and tok_a.is_triggered
        assert a_done.wait(timeout=0.6)
        assert results['A']['status'] == 'interrupted_by_user'
        assert results['A']['interrupt_reason'] == 'hud_stop_button'
        publish.set()
        allow_b.set()
        allow_cb.set()
        t_b.join(timeout=3.0)
        t_a.join(timeout=3.0)
        assert results['B']['status'] == 'success' and backend.calls == ['first', 'independent']
    finally:
        publish.set(); allow_b.set(); allow_cb.set()
        mgr.close('A', keep_hud=False); mgr.close('B', keep_hud=False)
        hud.close(); peer.shutdown()
