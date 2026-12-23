"""Event-driven offline regressions for direct session stop/pause continuity and signal publication gaps."""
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


def _click_signal(folder: Path, kind: str, seq: int) -> None:
    _atomic_write_json(folder, kind, {'id': f'sig-{kind}-{seq}', 'reason': f'hud_{kind}_button'})


class _MailboxPeer:
    """Offline mailbox peer speaking the real AnnotationHost command/_receive protocol."""

    def __init__(self, mailbox: Path) -> None:
        self.mailbox, self.visible = mailbox, False
        self.seen: list[tuple[str, bool]] = []
        self.before_reply = None
        self._stop = Event()
        self._thread = Thread(target=self._loop, name='test-session-hud-peer', daemon=True)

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
            self.visible = vis
            reply = {'id': cmd['id'], 'ok': True, 'hud_visible': self.visible}
            if callable(self.before_reply):
                self.before_reply(cmd)
            _atomic_write_json(self.mailbox, f"response-{cmd['id']}", reply)


@contextmanager
def _direct_rig(folder: Path):
    calls, seq = [], [0]
    peer = _MailboxPeer(folder)
    peer.start()
    host = AnnotationHost.__new__(AnnotationHost)
    host.mailbox, host.displays, host._lock = folder, [], Lock()
    host.process = SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda timeout=None: 0, kill=lambda: None)
    hud = DesktopOverlayHud(host_factory=lambda: host)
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
        _click_signal(folder, 'stop', seq[0])
        peer.visible = False

    def handoff(owner: str = 'A') -> dict:
        prior_stop, _detail, release = runtime.suspend_direct_session(owner, keep_hud=True)
        next_tok = HumanInterruptToken()
        try:
            if prior_stop:
                next_tok.trigger(prior_stop)
            else:
                assert hud.start(next_tok, label='B', required=True)
            return {'prior_stop': prior_stop, 'next_reason': next_tok.reason, 'next_active': hud.is_active_for(next_tok)}
        finally:
            release()

    with (
        patch.object(runtime, '_direct_sessions', mgr),
        patch.object(runtime, 'get_service', return_value=service),
        patch.object(session_hud, 'Win32LowLevelInputMonitor', return_value=fake_monitor),
    ):
        try:
            yield SimpleNamespace(
                peer=peer, hud=hud, mgr=mgr, calls=calls,
                dispatch=dispatch, wait_idle=wait_idle, prime=prime, stop=trigger_stop, handoff=handoff,
            )
        finally:
            for owner in list(mgr._sessions):
                mgr.close(owner)
            hud.close()
            peer.stop()


@pytest.mark.parametrize('mode', ['no_click', 'observed', 'on_disk'])
@pytest.mark.parametrize('action', ['next_call', 'suspend'])
def test_direct_stop_on_disk_is_settled_before_next_call_or_suspend(tmp_path, mode, action):
    with _direct_rig(tmp_path) as rig:
        token = rig.prime()
        seen, waiting, resume = Event(), Event(), Event()
        token.signal.register(seen.set)
        caller, real_read = current_thread(), Path.read_text

        def delay_watcher(path: Path, *args, **kwargs):
            if mode == 'on_disk' and path == tmp_path / 'stop.json' and current_thread() is not caller:
                waiting.set()
                assert resume.wait(5.0)
            return real_read(path, *args, **kwargs)

        with patch.object(Path, 'read_text', delay_watcher):
            try:
                if mode == 'on_disk':
                    assert waiting.wait(2.0)
                if mode != 'no_click':
                    rig.stop()
                if mode == 'observed':
                    assert seen.wait(2.0)
                answer = rig.dispatch('second') if action == 'next_call' else None
                after = rig.handoff() if not answer or answer['status'] == 'success' else None
            finally:
                resume.set()

        if mode == 'no_click':
            assert rig.calls == (['first', 'second'] if answer else ['first'])
            assert after['prior_stop'] is None and after['next_active']
        elif answer:
            assert rig.calls == ['first']
            assert answer['status'] == 'interrupted_by_user'
            assert answer.get('interrupt_reason') == 'hud_stop_button'
        else:
            assert after['prior_stop'] == 'hud_stop_button' and not after['next_active']


@pytest.mark.parametrize('when', ['pre_ack', 'between_calls'])
def test_on_disk_pause_blocks_continuation_until_resumed_once(tmp_path, when):
    with _direct_rig(tmp_path) as rig:
        entered, allow, paused, finished = Event(), Event(), Event(), Event()
        real_read, results = Path.read_text, []
        if when == 'between_calls':
            token = rig.prime()
            token.on_pause_change(lambda state: paused.set() if state else None)
        else:
            def before_reply(cmd: dict) -> None:
                if not entered.is_set() and cmd['visible']:
                    _click_signal(tmp_path, 'pause', 1)
                    entered.set()
                if cmd.get('paused'):
                    paused.set()
            rig.peer.before_reply = before_reply

        def invoke() -> None:
            results.append(rig.dispatch('second'))
            finished.set()

        worker = Thread(target=invoke, daemon=True)

        def delay_watcher(path: Path, *args, **kwargs):
            if when == 'between_calls' and path == tmp_path / 'pause.json' and current_thread() is not worker:
                entered.set()
                assert allow.wait(5.0)
            return real_read(path, *args, **kwargs)

        with patch.object(Path, 'read_text', delay_watcher):
            try:
                if when == 'between_calls':
                    assert entered.wait(2.0)
                    _click_signal(tmp_path, 'pause', 1)
                worker.start()
                assert entered.wait(2.0)
                if not paused.wait(0.5):
                    assert finished.wait(1.0)
                early = 'second' in rig.calls
                allow.set()
                assert paused.wait(2.0)
                _click_signal(tmp_path, 'pause', 2)
                worker.join(2.0)
                assert not worker.is_alive() and results and results[0]['status'] == 'success'
                assert rig.calls.count('second') == 1 and not early
            finally:
                allow.set()
                if worker.is_alive():
                    rig.mgr._sessions['A'].token.trigger('test-teardown')
                    worker.join(2.0)


@pytest.mark.parametrize('action', ['next_call', 'suspend'])
@pytest.mark.parametrize('hold', ['before_trigger', 'inside_callback'])
def test_claimed_stop_before_token_publication_still_blocks_and_never_waits_on_callback(tmp_path, action, hold):
    with _direct_rig(tmp_path) as rig:
        token = rig.prime()
        reached, allow, done = Event(), Event(), Event()
        outcomes = []

        def hold_once() -> None:
            if not reached.is_set():
                reached.set()
                assert allow.wait(5.0)

        orig_trigger = token.trigger

        def wrapped_trigger(reason: str, *args, **kwargs):
            if reason == 'hud_stop_button' and hold == 'before_trigger':
                hold_once()
            return orig_trigger(reason, *args, **kwargs)

        if hold == 'inside_callback':
            token.signal.register(hold_once)

        def run_boundary() -> None:
            try:
                outcomes.append(rig.handoff() if action == 'suspend' else rig.dispatch('second'))
            finally:
                done.set()

        with patch.object(token, 'trigger', wrapped_trigger):
            worker = Thread(target=run_boundary, daemon=True)
            try:
                rig.stop()
                assert reached.wait(2.0)
                assert token.is_triggered is (hold == 'inside_callback')
                worker.start()
                completed_while_held = done.wait(0.6)
            finally:
                allow.set()
                if worker.ident:
                    worker.join(3.0)

        assert not worker.is_alive() and outcomes
        if hold == 'inside_callback':
            assert completed_while_held
        if action == 'next_call':
            assert rig.calls == ['first'] and outcomes[0].get('interrupt_reason') == 'hud_stop_button'
        else:
            assert outcomes[0]['prior_stop'] == 'hud_stop_button' and not outcomes[0]['next_active']


@pytest.mark.parametrize('hold', ['before_toggle', 'inside_callback'])
def test_claimed_pause_publication_gap_and_nonblocking_callback(tmp_path, hold):
    with _direct_rig(tmp_path) as rig:
        token = rig.prime()
        reached, allow, done = Event(), Event(), Event()
        outcomes = []

        def hold_once(*_args) -> None:
            if not reached.is_set():
                reached.set()
                assert allow.wait(5.0)

        orig_toggle = token.toggle_pause

        def wrapped_toggle(reason: str = 'single_escape') -> bool:
            if reason == 'hud_pause_button' and hold == 'before_toggle':
                hold_once()
            return orig_toggle(reason)

        if hold == 'inside_callback':
            token.on_pause_change(hold_once)

        def run_op() -> None:
            try:
                outcomes.append(rig.handoff() if hold == 'inside_callback' else rig.dispatch('second'))
            finally:
                done.set()

        with patch.object(token, 'toggle_pause', wrapped_toggle):
            worker = Thread(target=run_op, daemon=True)
            try:
                _click_signal(tmp_path, 'pause', 1)
                assert reached.wait(2.0)
                worker.start()
                if hold == 'inside_callback':
                    assert done.wait(1.0)
                else:
                    assert not done.wait(0.25) and 'second' not in rig.calls
                    allow.set()
                    assert not done.wait(0.25) and 'second' not in rig.calls
                    _click_signal(tmp_path, 'pause', 2)
                    assert done.wait(2.0)
            finally:
                allow.set()
                if worker.is_alive():
                    token.trigger('test-teardown')
                if worker.ident:
                    worker.join(3.0)

        assert not worker.is_alive() and outcomes
        if hold == 'before_toggle':
            assert rig.calls == ['first', 'second'] and outcomes[0]['status'] == 'success'
        else:
            assert outcomes[0]['prior_stop'] is None and outcomes[0]['next_active']


def test_stop_settlement_does_not_block_on_slow_status_write_or_break_independent_owner(tmp_path):
    with _direct_rig(tmp_path) as rig:
        rig.prime('A')
        write_started, release_write, done = Event(), Event(), Event()
        answers = []

        def hold_status(cmd: dict) -> None:
            if cmd['text'] == 'slow-status':
                write_started.set()
                assert release_write.wait(5.0)

        rig.peer.before_reply = hold_status
        rig.hud.update_status('slow-status')
        assert write_started.wait(2.0)
        rig.stop()

        worker = Thread(target=lambda: (answers.append(rig.dispatch('second', 'A')), done.set()), daemon=True)
        try:
            worker.start()
            assert done.wait(1.0)
        finally:
            release_write.set()
            worker.join(2.0)

        assert rig.calls == ['first'] and answers[0].get('interrupt_reason') == 'hud_stop_button'
        rig.peer.before_reply = None
        # Independent owner B on the same warm host is not affected by A's handled stop.
        b_reply = rig.dispatch('third', 'B')
        assert b_reply['status'] == 'success' and 'third' in rig.calls


def test_optional_direct_continuation_with_corrupt_stop_does_not_interrupt_and_recovers(tmp_path):
    with _direct_rig(tmp_path) as rig:
        rig.prime('A')
        _atomic_write_json(tmp_path, 'stop', {'id': False})
        reply = rig.dispatch('second', 'A')
        assert reply['status'] == 'success' and rig.calls == ['first', 'second']
        (tmp_path / 'stop.json').unlink(missing_ok=True)
        recovery = rig.dispatch('third', 'A')
        assert recovery['status'] == 'success' and rig.calls == ['first', 'second', 'third']
