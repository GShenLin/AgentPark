"""Deterministic offline regressions for HUD handoff signal transfer, publication wakeups, and initial-drain host exit."""
from __future__ import annotations

from contextlib import contextmanager
import json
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


def _click(folder: Path, kind: str, seq: int = 1) -> None:
    _atomic_write_json(folder, kind, {'id': f'sig-{kind}-{seq}', 'reason': f'hud_{kind}_button'})


def _watch_token(token: HumanInterruptToken, kind: str) -> Event:
    done = Event()
    (token.on_pause_change(lambda p: done.set() if p else None) if kind == 'pause' else token.signal.register(done.set))
    return done


class _MailboxPeer:
    """Offline mailbox peer speaking the real AnnotationHost command/_receive protocol."""

    def __init__(self, mailbox: Path) -> None:
        self.mailbox, self.visible, self.seen, self.before_reply, self._stop = mailbox, False, [], None, Event()
        self._thread = Thread(target=self._loop, name='test-transfer-peer', daemon=True)
        self.host = AnnotationHost.__new__(AnnotationHost)
        self.host.mailbox, self.host.displays, self.host._lock = mailbox, [], Lock()
        self.host.process = SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda timeout=None: 0, kill=lambda: None)

    def start(self) -> None: self._thread.start()
    def stop(self) -> None: self._stop.set(); self._thread.join(timeout=2.0)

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
            self.visible = vis
            reply = {'id': cmd['id'], 'ok': True, 'hud_visible': self.visible}
            if callable(self.before_reply):
                self.before_reply(cmd)
            _atomic_write_json(self.mailbox, f"response-{cmd['id']}", reply)


@contextmanager
def _pair(folder: Path):
    peer = _MailboxPeer(folder)
    peer.start()
    hud = DesktopOverlayHud(host_factory=lambda: peer.host)
    try:
        yield peer, hud
    finally:
        hud.close()
        peer.stop()


@contextmanager
def _direct_rig(folder: Path):
    calls, seq = [], [0]
    with _pair(folder) as (peer, hud):
        mgr = session_hud.DirectDesktopSessionManager(idle_timeout_sec=0, hud_factory=lambda: hud, enabled=lambda: True)
        service = ComputerUseService(backend=SimpleNamespace(launch=lambda app: calls.append(app) or {'launched': app}))
        fake_monitor = SimpleNamespace(start=lambda: True, stop=lambda: None)

        def dispatch(app: str, owner: str = 'A') -> dict:
            return json.loads(runtime.dispatch('launch_app', {'app': app}, SimpleNamespace(_computer_use_owner=owner)))

        def wait_idle() -> None:
            with hud._updates:
                assert hud._updates.wait_for(lambda: not hud._writing and hud._pending is None, timeout=2.0)

        def prime(owner: str = 'A') -> HumanInterruptToken:
            assert dispatch('first', owner)['status'] == 'success'
            wait_idle()
            tok = mgr._sessions[owner].token
            assert hud.is_active_for(tok)
            return tok

        def trigger_stop() -> None:
            seq[0] += 1
            _click(folder, 'stop', seq[0])
            peer.visible = False

        with (
            patch.object(runtime, '_direct_sessions', mgr),
            patch.object(runtime, 'get_service', return_value=service),
            patch.object(session_hud, 'Win32LowLevelInputMonitor', return_value=fake_monitor),
        ):
            try:
                yield SimpleNamespace(peer=peer, hud=hud, mgr=mgr, calls=calls, dispatch=dispatch, wait_idle=wait_idle, prime=prime, stop=trigger_stop)
            finally:
                for owner in list(mgr._sessions):
                    mgr.close(owner)


@pytest.mark.parametrize('signal', ['stop', 'pause'])
@pytest.mark.parametrize('timing', ['handled', 'before_read', 'after_read', 'during_old_write'])
def test_handoff_settles_previous_active_owner_signal_without_affecting_new_owner(tmp_path, signal, timing):
    with _pair(tmp_path) as (peer, hud):
        a, b = HumanInterruptToken(), HumanInterruptToken()
        got_a, got_b = _watch_token(a, signal), _watch_token(b, 'stop')
        assert hud.start(a, label='A', required=True)
        watcher, real_read, real_wait = hud._watcher, Path.read_text, hud._updates.wait
        held, allow, writing, release_write, waiting = (Event() for _ in range(5))
        outcomes = []
        other = Thread(target=lambda: outcomes.append(hud.start(b, label='B', required=True)), daemon=True)

        def gate_wait(timeout=None):
            if current_thread() is other:
                waiting.set()
            return real_wait(timeout)

        def gate_read(path: Path, *args, **kwargs):
            can_hold = current_thread() is watcher and path == tmp_path / f'{signal}.json' and not held.is_set()
            if can_hold and timing in ('before_read', 'during_old_write'):
                held.set(); assert allow.wait(5.0)
            raw = real_read(path, *args, **kwargs)
            if can_hold and timing == 'after_read':
                held.set(); assert allow.wait(5.0)
            return raw

        def hold_old_write(cmd: dict) -> None:
            if cmd['text'] == 'A-writing':
                writing.set(); assert release_write.wait(5.0)

        peer.before_reply = hold_old_write
        with patch.object(Path, 'read_text', gate_read), patch.object(hud._updates, 'wait', gate_wait):
            try:
                if timing in ('before_read', 'during_old_write'):
                    assert held.wait(2.0)
                if timing == 'during_old_write':
                    hud.update_status('A-writing', token=a)
                    assert writing.wait(2.0)
                    other.start(); assert waiting.wait(2.0)
                assert peer.visible and peer.seen[-1][0].startswith('A')
                _click(tmp_path, signal, 1)
                if signal == 'stop':
                    peer.visible = False
                if timing == 'handled':
                    assert got_a.wait(2.0)
                if timing == 'after_read':
                    assert held.wait(2.0)
                (release_write.set if timing == 'during_old_write' else other.start)()
                other.join(1.5)
            finally:
                allow.set(); release_write.set()
                if other.ident:
                    other.join(3.0)
        assert not other.is_alive() and outcomes == [True]
        assert hud.is_active_for(b) and peer.visible and not b.is_triggered and not b.is_paused
        assert got_a.wait(0.5) and (a.reason == 'hud_stop_button' if signal == 'stop' else a.is_paused)
        _click(tmp_path, 'stop', 2); peer.visible = False
        assert got_b.wait(2.0) and b.reason == 'hud_stop_button'


@pytest.mark.parametrize('mode', ['no_click', 'consumed', 'on_disk'])
def test_cross_owner_handoff_preserves_old_owner_stop_before_a_resumes(tmp_path, mode):
    with _direct_rig(tmp_path) as rig:
        a = rig.prime('A')
        got_a, caller, real_read, reached, allow = _watch_token(a, 'stop'), current_thread(), Path.read_text, Event(), Event()

        def hold_watcher(path: Path, *args, **kwargs):
            if mode == 'on_disk' and path == tmp_path / 'stop.json' and current_thread() is not caller:
                reached.set(); assert allow.wait(5.0)
            return real_read(path, *args, **kwargs)

        with patch.object(Path, 'read_text', hold_watcher):
            try:
                if mode == 'on_disk':
                    assert reached.wait(2.0)
                if mode != 'no_click':
                    rig.stop()
                if mode == 'consumed':
                    assert got_a.wait(2.0)
                other = rig.dispatch('independent', 'B'); rig.wait_idle()
                b = rig.mgr._sessions['B'].token
                b_active = rig.hud.is_active_for(b)
                resumed = rig.dispatch('resume_a', 'A'); rig.wait_idle()
            finally:
                allow.set()
        assert other['status'] == 'success' and b_active and b.reason is None
        if mode == 'no_click':
            assert resumed['status'] == 'success' and rig.calls == ['first', 'independent', 'resume_a']
        else:
            assert rig.calls == ['first', 'independent']
            assert resumed['status'] == 'interrupted_by_user' and resumed.get('interrupt_reason') == 'hud_stop_button'


@pytest.mark.parametrize('owner', ['A', 'B'])
@pytest.mark.parametrize('phase', ['before_toggle', 'inside_callback'])
def test_initial_pause_publication_blocks_same_owner_and_lets_other_owner_progress(tmp_path, phase, owner):
    with _direct_rig(tmp_path) as rig:
        entered, release, published, finished_second, shown = (Event() for _ in range(5))
        replies, orig_toggle = {}, HumanInterruptToken.toggle_pause

        def hold() -> None:
            entered.set(); assert release.wait(5.0)

        def on_pause(value: bool) -> None:
            if value:
                published.set()
                if phase == 'inside_callback':
                    hold()

        def on_show(cmd: dict) -> None:
            if cmd['visible'] and not shown.is_set():
                shown.set(); rig.mgr._sessions['A'].token.on_pause_change(on_pause); _click(tmp_path, 'pause', 1)

        def gate_toggle(tok, *args, **kwargs):
            if current_thread() is first and phase == 'before_toggle':
                hold()
            return orig_toggle(tok, *args, **kwargs)

        first = Thread(target=lambda: replies.__setitem__('first', rig.dispatch('first', 'A')), daemon=True)
        second = Thread(target=lambda: (replies.__setitem__('second', rig.dispatch('second', owner)), finished_second.set()), daemon=True)
        rig.peer.before_reply = on_show
        with patch.object(HumanInterruptToken, 'toggle_pause', gate_toggle):
            a = None
            try:
                first.start(); assert entered.wait(2.0)
                a = rig.mgr._sessions['A'].token
                second.start()
                ran_while_held = finished_second.wait(0.6)
                release.set(); assert published.wait(2.0) and a.is_paused
                if owner == 'B':
                    assert finished_second.wait(2.0)
                before_resume = list(rig.calls); assert a.resume()
            finally:
                release.set()
                if a is not None and a.is_paused:
                    a.resume()
                first.join(3.0)
                if second.ident:
                    second.join(3.0)
        assert not first.is_alive() and not second.is_alive()
        assert sorted(rig.calls) == ['first', 'second'] and all(r['status'] == 'success' for r in replies.values())
        assert before_resume == ([] if owner == 'A' else ['second'])
        if phase == 'inside_callback' and owner == 'B':
            assert ran_while_held


@pytest.mark.parametrize('owner', ['A', 'B'])
def test_queued_same_token_wakes_immediately_after_stop_published_even_while_callback_blocks(tmp_path, owner):
    with _direct_rig(tmp_path) as rig:
        at_trigger, publish, at_callback, release, waiting, finished, shown = (Event() for _ in range(7))
        replies, real_trigger, real_wait = {}, HumanInterruptToken.trigger, rig.hud._updates.wait

        def blocking_cb() -> None:
            at_callback.set(); assert release.wait(5.0)

        def on_show(cmd: dict) -> None:
            if cmd['visible'] and not shown.is_set():
                shown.set(); rig.mgr._sessions['A'].token.signal.register(blocking_cb); rig.stop()

        def gate_trigger(tok, reason, *args, **kwargs):
            if current_thread() is first and reason == 'hud_stop_button':
                at_trigger.set(); assert publish.wait(5.0)
            return real_trigger(tok, reason, *args, **kwargs)

        def gate_wait(timeout=None):
            if current_thread() is other:
                waiting.set()
            return real_wait(timeout)

        first = Thread(target=lambda: replies.__setitem__('first', rig.dispatch('first', 'A')), daemon=True)
        other = Thread(target=lambda: (replies.__setitem__('second', rig.dispatch('second', owner)), finished.set()), daemon=True)
        rig.peer.before_reply = on_show
        with patch.object(HumanInterruptToken, 'trigger', gate_trigger), patch.object(rig.hud._updates, 'wait', gate_wait):
            try:
                first.start()
                assert at_trigger.wait(2.0)
                a = rig.mgr._sessions['A'].token
                other.start()
                (waiting if owner == 'A' else finished).wait(0.5)
                publish.set()
                assert at_callback.wait(2.0) and a.is_triggered and a.reason == 'hud_stop_button'
                returned_during_callback = finished.wait(0.7)
            finally:
                publish.set(); release.set()
                first.join(3.0)
                if other.ident:
                    other.join(3.0)
        assert not first.is_alive() and not other.is_alive() and returned_during_callback
        assert replies['first'].get('interrupt_reason') == 'hud_stop_button'
        if owner == 'A':
            assert not rig.calls and replies['second'].get('interrupt_reason') == 'hud_stop_button'
        else:
            assert rig.calls == ['second'] and replies['second']['status'] == 'success'


@pytest.mark.parametrize('exit_during_read', [False, True], ids=['alive', 'exits'])
@pytest.mark.parametrize('clicked', [False, True], ids=['control', 'stop'])
def test_host_exit_during_initial_signal_drain_preserves_stop_and_rejects_false_success(tmp_path, exit_during_read, clicked):
    with _direct_rig(tmp_path) as rig:
        old = HumanInterruptToken()
        assert rig.hud.start(old, label='previous', required=True)
        watcher, caller, real_read = rig.hud._watcher, current_thread(), Path.read_text
        displayed, gone, read_done = Event(), Event(), Event()
        real_start, meta = rig.hud.start, {}

        def on_show(cmd: dict) -> None:
            if cmd['visible'] and not displayed.is_set():
                if clicked:
                    rig.stop()
                displayed.set()

        def trace_start(tok, **kwargs):
            ok = real_start(tok, **kwargs)
            meta.update(returned=ok, active=rig.hud.is_active_for(tok), reason=tok.reason)
            return ok

        def at_read(path: Path, *args, **kwargs):
            if current_thread() is not caller or path != tmp_path / 'stop.json' or not displayed.is_set() or read_done.is_set():
                return real_read(path, *args, **kwargs)
            try:
                return real_read(path, *args, **kwargs)
            finally:
                read_done.set()
                if exit_during_read:
                    gone.set(); rig.peer.visible = False; watcher.join(0.6)
                    meta['watcher_finished'] = not watcher.is_alive()

        rig.peer.before_reply = on_show
        rig.peer.host.process.poll = lambda: 1 if gone.is_set() else None
        with patch.object(Path, 'read_text', at_read), patch.object(rig.hud, 'start', trace_start):
            result = rig.dispatch('after_reply')
        assert read_done.is_set() and not old.is_triggered
        if clicked:
            assert rig.calls == [] and result.get('interrupt_reason') == 'hud_stop_button'
            if exit_during_read:
                assert not meta['returned'] and not meta['active']
        else:
            assert result['status'] == 'success' and rig.calls == ['after_reply']
            if meta.get('watcher_finished'):
                assert not meta['returned'] and not meta['active']


@pytest.mark.parametrize('clicked', [False, True], ids=['control', 'stop'])
def test_required_start_host_exit_during_initial_drain_reports_stop_or_hud_closed(tmp_path, clicked):
    with _pair(tmp_path) as (peer, hud):
        old, current = HumanInterruptToken(), HumanInterruptToken()
        assert hud.start(old, label='previous', required=True)
        watcher, caller, real_read = hud._watcher, current_thread(), Path.read_text
        displayed, gone, read_done = Event(), Event(), Event()

        def on_show(cmd: dict) -> None:
            if cmd['text'] == 'current' and not displayed.is_set():
                if clicked:
                    _click(tmp_path, 'stop', 1); peer.visible = False
                displayed.set()

        def at_read(path: Path, *args, **kwargs):
            if current_thread() is not caller or path != tmp_path / 'stop.json' or not displayed.is_set() or read_done.is_set():
                return real_read(path, *args, **kwargs)
            try:
                return real_read(path, *args, **kwargs)
            finally:
                read_done.set(); gone.set(); peer.visible = False; watcher.join(0.6)

        peer.before_reply = on_show
        peer.host.process.poll = lambda: 1 if gone.is_set() else None
        with patch.object(Path, 'read_text', at_read):
            attached = hud.start(current, label='current', required=True)
        assert not attached and not hud.is_active_for(current) and not old.is_triggered
        assert current.reason == ('hud_stop_button' if clicked else 'hud_closed')
