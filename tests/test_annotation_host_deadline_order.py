"""Deterministic offline tests for deadline crossing, post-ok fatal priority, and final-poll ordering."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.desktop_annotations import host as host_module
from src.desktop_annotations.host import AnnotationHost


_FAILURE = 'peer reported a final error'
_FATAL = 'lease stopped after display change'
_WIN_ONLY = pytest.mark.skipif(os.name != 'nt', reason='Requires Windows host/sharing handles')

_MODES = {
    'timely-ok': 'ok',
    'read-cross-ok': '限定时间',
    'read-cross-error': _FAILURE,
    'read-cross-ok-exit': '进程已退出',
    'read-cross-ok-exit-fatal': _FATAL,
    'final-poll-alive': '限定时间',
    'final-poll-exit': '进程已退出',
    'final-poll-error': _FAILURE,
    'final-poll-fatal': _FATAL,
    'final-poll-ok-then-fatal': _FATAL,
    'ok-then-fatal-during-read': _FATAL,
    'ok-then-fatal-during-poll': _FATAL,
}


@pytest.mark.parametrize('phase', [pytest.param('start', marks=_WIN_ONLY), 'command'])
@pytest.mark.parametrize('mode', list(_MODES))
def test_receive_enforces_deadline_and_fatal_priority_across_read_and_poll_interleavings(tmp_path, phase, mode):
    box = tmp_path / 'lease'
    clock = 0.0
    limit = 15.0 if phase == 'start' else 5.0
    commands: list[str] = []
    writes: list[str] = []
    terminated = False
    closing = False
    raw_replace, raw_read, raw_close = Path.replace, Path.read_text, AnnotationHost.close

    def publish(kind: str) -> None:
        identity = 'fatal' if kind == 'fatal' else ('ready' if phase == 'start' else commands[0])
        assert kind not in writes
        payload = {'id': identity, 'ok': kind == 'ok'}
        if kind == 'ok':
            payload.update(displays=[], hud_visible=True)
        else:
            payload['error'] = _FATAL if kind == 'fatal' else _FAILURE
        target = box / f'response-{identity}.json'
        pending = target.with_suffix('.tmp')
        pending.write_text(json.dumps(payload), encoding='utf-8')
        raw_replace(pending, target)
        writes.append(kind)

    def observe_replace(path: Path, target: Path):
        result = raw_replace(path, target)
        if target == box / 'command.json':
            commands.append(json.loads(raw_read(target, encoding='utf-8'))['id'])
        return result

    def fake_sleep(delta: float) -> None:
        nonlocal clock
        assert clock < limit and 0 < delta <= limit - clock + 1e-9
        wake = round(clock + delta, 9)
        if wake >= limit and mode == 'final-poll-ok-then-fatal':
            clock = round((clock + limit) / 2, 9)
            publish('ok')
        clock = wake

    def observe_read(path: Path, *args, **kw):
        nonlocal clock
        if path.parent != box or not path.name.startswith('response-'):
            return raw_read(path, *args, **kw)
        is_fatal = path.name == 'response-fatal.json'
        if not is_fatal and not writes and limit - 0.031 <= clock < limit:
            if mode.startswith('read-cross'):
                clock = limit + 0.001
                publish('error' if mode == 'read-cross-error' else 'ok')
                clock = limit + 0.002
            elif mode == 'timely-ok' or mode.startswith('ok-then-fatal'):
                publish('ok')
                if mode == 'ok-then-fatal-during-read':
                    publish('fatal')
        return raw_read(path, *args, **kw)

    class FakePeer:
        def poll(self):
            nonlocal terminated
            if not closing and not terminated:
                if mode == 'ok-then-fatal-during-poll' and writes == ['ok']:
                    publish('fatal')
                if mode.startswith('final-poll-') and clock >= limit:
                    if mode in ('final-poll-fatal', 'final-poll-ok-then-fatal'):
                        publish('fatal')
                    elif mode == 'final-poll-error':
                        publish('error')
                    terminated = mode != 'final-poll-alive'
                if mode.startswith('read-cross-ok-exit') and writes:
                    if mode.endswith('fatal'):
                        publish('fatal')
                    terminated = True
            return 1 if terminated else None

        def terminate(self):
            nonlocal terminated
            terminated = True

        def wait(self, timeout):
            assert terminated
            return 1

    def fake_popen(*args, **kwargs):
        nonlocal box
        (box,) = (tmp_path / '.runtime/annotations').iterdir()
        return FakePeer()

    def wrapped_close(client):
        nonlocal closing
        closing = True
        return raw_close(client)

    client = None
    if phase == 'command':
        box.mkdir()
        client = AnnotationHost.__new__(AnnotationHost)
        client.mailbox, client.process, client._lock = box, FakePeer(), Lock()

    with (
        patch.object(host_module, 'desktop_host_executable', return_value=Path(__file__)),
        patch.object(host_module, 'desktop_host_env', return_value={}),
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher,
        patch.object(host_module, 'time', SimpleNamespace(monotonic=lambda: clock, sleep=fake_sleep)),
        patch.object(AnnotationHost, 'close', wrapped_close),
        patch.object(Path, 'replace', observe_replace),
        patch.object(Path, 'read_text', observe_read),
    ):
        try:
            if phase == 'start':
                client = AnnotationHost(tmp_path)
                assert client.displays == []
            else:
                assert client.command({'action': 'ping'})['ok'] is True
        except RuntimeError as exc:
            actual = str(exc)
        else:
            actual = 'ok'
        finally:
            if client is not None:
                client.close()

    assert not box.exists()
    assert (launcher.call_count, len(commands)) == ((1, 0) if phase == 'start' else (0, 1))
    expected = _MODES[mode]
    if expected == 'ok':
        assert actual == 'ok'
    else:
        assert expected in actual


@_WIN_ONLY
@pytest.mark.parametrize('when', ['before-read', 'during-poll'])
@pytest.mark.parametrize('mode', ['clear', 'once', 'always'])
def test_alive_peer_fatal_after_ok_retries_windows_lock_and_preserves_denial(tmp_path, when, mode):
    import _winapi

    box = tmp_path / 'lease'
    box.mkdir()
    peer = AnnotationHost.__new__(AnnotationHost)
    peer.mailbox = box
    reason = 'terminal failure while peer still alive'
    identity = 'd' * 32
    fatal = box / 'response-fatal.json'
    elapsed = 0.0
    denials: list[PermissionError] = []
    real_read = Path.read_text

    def publish(reply_id: str, payload: dict) -> None:
        data = {'id': reply_id, **payload}
        pending = box / f'response-{reply_id}.tmp'
        pending.write_text(json.dumps(data), encoding='utf-8')
        pending.replace(pending.with_suffix('.json'))

    publish(identity, {'ok': True, 'hud_visible': True})
    if when == 'before-read':
        publish('fatal', {'ok': False, 'error': reason})

    def poll():
        if when == 'during-poll' and not fatal.is_file():
            publish('fatal', {'ok': False, 'error': reason})
        return None

    def read_with_lock(path: Path, *args, **kwargs):
        if path != fatal or mode == 'clear' or (mode == 'once' and denials):
            return real_read(path, *args, **kwargs)
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            return real_read(path, *args, **kwargs)
        except PermissionError as exc:
            denials.append(exc)
            raise
        finally:
            _winapi.CloseHandle(handle)

    def fake_sleep(seconds: float) -> None:
        nonlocal elapsed
        assert 0 < seconds <= 0.08 - elapsed + 1e-9
        elapsed += seconds

    peer.process = SimpleNamespace(poll=poll)
    try:
        with (
            patch.object(host_module, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=fake_sleep)),
            patch.object(Path, 'read_text', read_with_lock),
        ):
            if mode == 'always':
                with pytest.raises(PermissionError) as exc_info:
                    peer._receive(identity, 0.08)
                assert exc_info.value in denials
                assert elapsed >= 0.08 and len(denials) > 1
            else:
                with pytest.raises(RuntimeError, match=reason):
                    peer._receive(identity, 0.08)
                if mode == 'once':
                    assert len(denials) == 1
                else:
                    assert not denials and elapsed == 0.0
    finally:
        peer.process = SimpleNamespace(poll=lambda: 1)
        peer.close()
        assert not box.exists()


_UNLOCK_MODES = {
    'direct-ok': 'success', 'poll-before': 'success', 'poll-exact': 'timeout', 'poll-late': 'timeout',
    'once-early': 'success', 'once-at-limit': 'timeout', 'once-at-limit-exit': 'exit',
    'once-at-limit-error': _FAILURE, 'once-at-limit-fatal': _FATAL,
    'always-at-limit': 'denied', 'always-at-limit-exit': 'denied',
    'unlocked-last-wait': 'timeout', 'unlocked-last-wait-exit': 'exit',
}


@pytest.mark.parametrize('phase', [pytest.param('start', marks=_WIN_ONLY), 'command'])
@pytest.mark.parametrize('mode', [pytest.param(m, marks=_WIN_ONLY) if m.startswith(('once-', 'always-')) else m for m in _UNLOCK_MODES])
def test_final_readable_ok_after_prior_permission_error_uses_final_outcome(tmp_path, phase, mode):
    box, limit, now = tmp_path / 'lease', (15.0 if phase == 'start' else 5.0), 0.0
    sent, denials, waits, posted = [], [], [], set()
    ok_reads, terminated, closing, handle = 0, False, False, None
    base_read, base_replace, base_close = Path.read_text, Path.replace, AnnotationHost.close

    def post(kind: str) -> Path:
        identity = 'fatal' if kind == 'fatal' else ('ready' if phase == 'start' else sent[0])
        assert identity not in posted
        target = box / f'response-{identity}.json'
        payload = {'id': identity, 'ok': kind == 'ok'}
        if kind == 'ok':
            payload.update(displays=[], hud_visible=True)
        else:
            payload['error'] = _FATAL if kind == 'fatal' else _FAILURE
        tmp = target.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload), encoding='utf-8')
        base_replace(tmp, target)
        posted.add(identity)
        return target

    def publish_first() -> None:
        nonlocal handle
        path = post('error' if mode.endswith('-error') else 'ok')
        if mode.startswith(('once-', 'always-')):
            import _winapi
            handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)

    def release() -> None:
        nonlocal handle
        if handle is not None:
            import _winapi
            _winapi.CloseHandle(handle)
            handle = None

    def fake_sleep(delta: float) -> None:
        nonlocal now
        assert 0 < delta <= limit - now + 1e-9 and now < limit
        wake = round(now + delta, 9)
        waits.append(delta)
        if mode.startswith('once-') and denials and handle is not None:
            now = round((now + wake) / 2, 9)
            release()
        if mode.startswith('unlocked-') and wake == limit:
            now = round((now + wake) / 2, 9)
            publish_first()
        now = wake

    def observe_read(path: Path, *args, **kwargs):
        nonlocal ok_reads
        if path.parent != box or not path.name.startswith('response-'):
            return base_read(path, *args, **kwargs)
        if not posted and path.name != 'response-fatal.json' and not mode.startswith('unlocked-'):
            if mode in ('direct-ok', 'once-early') or mode.startswith('poll-') or 0 < limit - now <= 0.031:
                publish_first()
        try:
            raw = base_read(path, *args, **kwargs)
        except PermissionError as exc:
            denials.append(exc)
            raise
        if json.loads(raw).get('ok') is True:
            ok_reads += 1
        return raw

    def observe_replace(path: Path, target: Path):
        res = base_replace(path, target)
        if target == box / 'command.json':
            sent.append(json.loads(base_read(target, encoding='utf-8'))['id'])
        return res

    class FakePeer:
        def poll(self):
            nonlocal terminated, now
            if not closing and not terminated:
                if mode.startswith('poll-') and posted:
                    now = limit + {'poll-before': -0.001, 'poll-exact': 0.0, 'poll-late': 0.001}[mode]
                if now >= limit:
                    if mode.endswith('-fatal') and 'fatal' not in posted:
                        post('fatal')
                    terminated = mode.endswith('-exit')
            return 1 if terminated else None

        def terminate(self):
            nonlocal terminated
            terminated = True

        def wait(self, timeout):
            assert terminated
            return 1

    def fake_popen(*args, **kwargs):
        nonlocal box
        (box,) = (tmp_path / '.runtime/annotations').iterdir()
        return FakePeer()

    def wrapped_close(client):
        nonlocal closing
        closing = True
        release()
        return base_close(client)

    client = None
    if phase == 'command':
        box.mkdir()
        client = AnnotationHost.__new__(AnnotationHost)
        client.process, client.mailbox, client._lock = FakePeer(), box, Lock()

    with (
        patch.object(host_module, 'desktop_host_executable', return_value=Path(__file__)),
        patch.object(host_module, 'desktop_host_env', return_value={}),
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher,
        patch.object(host_module, 'time', SimpleNamespace(monotonic=lambda: now, sleep=fake_sleep)),
        patch.object(AnnotationHost, 'close', wrapped_close),
        patch.object(Path, 'read_text', observe_read),
        patch.object(Path, 'replace', observe_replace),
    ):
        try:
            if phase == 'start':
                client = AnnotationHost(tmp_path)
                assert client.displays == []
            else:
                assert client.command({'action': 'ping'})['ok'] is True
        except (PermissionError, RuntimeError) as exc:
            denied = exc if phase == 'start' else exc.__cause__
            if isinstance(denied, PermissionError):
                assert denied is denials[-1]
                actual = 'denied'
            elif '进程已退出' in str(exc):
                actual = 'exit'
            elif '限定时间' in str(exc):
                actual = 'timeout'
            else:
                actual = str(exc)
        else:
            actual = 'success'
        finally:
            if client is not None:
                client.close()
            release()

    assert not box.exists() and (launcher.call_count, len(sent)) == ((1, 0) if phase == 'start' else (0, 1))
    if mode == 'direct-ok' or mode.startswith('poll-'):
        assert not waits and ok_reads == 1
    if mode.startswith('once-'):
        assert len(denials) == 1
    if mode.startswith('always-'):
        assert len(denials) >= 2
    assert actual == _UNLOCK_MODES[mode]
