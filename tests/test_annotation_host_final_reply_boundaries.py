"""Deterministic offline tests for post-exit locked reply retries and last-wait deadline checks."""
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


_FAILURE = 'peer failed during final paint'
_WIN_ONLY = pytest.mark.skipif(os.name != 'nt', reason='Requires Windows host/sharing handles')


def _publish_reply(mailbox: Path, identity: str, *, ok: bool = False, error: str = _FAILURE) -> Path:
    target = mailbox / f'response-{identity}.json'
    pending = target.with_suffix('.tmp')
    payload = {'id': identity, 'ok': ok}
    if ok:
        payload['displays'] = []
    else:
        payload['error'] = error
    pending.write_text(json.dumps(payload), encoding='utf-8')
    return pending.replace(target)


def _read_under_windows_exclusive_lock(path: Path, real_read, *args, **kwargs):
    import _winapi

    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        return real_read(path, *args, **kwargs)
    finally:
        _winapi.CloseHandle(handle)


@pytest.mark.parametrize('phase', [pytest.param('start', marks=_WIN_ONLY), 'command'])
@pytest.mark.parametrize(
    ('kind', 'lock_mode', 'initial_ok'),
    [
        ('missing', 'never', False),
        ('fatal', 'never', False),
        ('fatal', 'never', True),
        ('error', 'never', False),
        pytest.param('fatal', 'once', False, marks=_WIN_ONLY),
        pytest.param('error', 'once', False, marks=_WIN_ONLY),
        pytest.param('fatal', 'once', True, marks=_WIN_ONLY),
        pytest.param('fatal', 'always', False, marks=_WIN_ONLY),
    ],
)
def test_final_error_reply_handles_real_windows_sharing_lock_within_deadline(
    tmp_path, phase, kind, lock_mode, initial_ok
):
    mailbox = tmp_path / 'lease'
    launches = 0
    commands: list[str] = []
    read_denials: list[PermissionError] = []
    published: Path | None = None
    sleeps: list[float] = []
    elapsed = 0.0
    real_replace = Path.replace
    real_read = Path.read_text
    limit = 15.0 if phase == 'start' else 5.0

    def fake_sleep(duration: float) -> None:
        nonlocal elapsed
        assert duration > 0
        elapsed += duration
        sleeps.append(duration)
        assert elapsed <= limit + 0.04

    def observe_replace(path: Path, target: Path):
        result = real_replace(path, target)
        if target == mailbox / 'command.json':
            cmd_id = json.loads(real_read(target, encoding='utf-8'))['id']
            commands.append(cmd_id)
            if initial_ok:
                _publish_reply(mailbox, cmd_id, ok=True)
        return result

    class ExitedPeer:
        def poll(self):
            nonlocal published
            if published is None and kind != 'missing':
                target_id = 'fatal' if kind == 'fatal' else ('ready' if phase == 'start' else commands[-1])
                published = _publish_reply(mailbox, target_id, ok=False)
            return 1

    def fake_popen(*args, **kwargs):
        nonlocal mailbox, launches
        launches += 1
        (mailbox,) = (tmp_path / '.runtime/annotations').iterdir()
        if initial_ok:
            _publish_reply(mailbox, 'ready', ok=True)
        return ExitedPeer()

    def locked_read(path: Path, *args, **kwargs):
        if published is None or path != published or lock_mode == 'never' or (lock_mode == 'once' and read_denials):
            return real_read(path, *args, **kwargs)
        try:
            return _read_under_windows_exclusive_lock(path, real_read, *args, **kwargs)
        except PermissionError as exc:
            read_denials.append(exc)
            raise

    if phase == 'command':
        mailbox.mkdir()
        client = AnnotationHost.__new__(AnnotationHost)
        client._lock = Lock()
        client.process = ExitedPeer()
        client.mailbox = mailbox

    with (
        patch.object(host_module, 'desktop_host_executable', return_value=Path(__file__)),
        patch.object(host_module, 'desktop_host_env', return_value={}),
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen),
        patch.object(host_module, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=fake_sleep)),
        patch.object(Path, 'replace', observe_replace),
        patch.object(Path, 'read_text', locked_read),
    ):
        with pytest.raises((OSError, RuntimeError)) as exc_info:
            if phase == 'start':
                AnnotationHost(tmp_path)
            else:
                client.command({'action': 'ping'})

    err = exc_info.value
    if phase == 'command':
        assert len(commands) == 1 and launches == 0
        if published is not None:
            assert published.exists()
        client.close()
    else:
        assert launches == 1 and not commands
    assert not mailbox.exists()

    if kind == 'missing':
        assert '进程已退出' in str(err)
        assert not sleeps
    elif lock_mode == 'always':
        assert read_denials
        if phase == 'start':
            assert isinstance(err, PermissionError)
        else:
            assert isinstance(err, RuntimeError)
            assert isinstance(err.__cause__, PermissionError)
        assert elapsed <= limit + 0.04
    else:
        assert _FAILURE in str(err)
        if lock_mode == 'once':
            assert len(read_denials) == 1
            assert len(sleeps) == 1
        else:
            assert not read_denials and not sleeps


@pytest.mark.parametrize('phase', [pytest.param('start', marks=_WIN_ONLY), 'command'])
@pytest.mark.parametrize('mode', ['none', 'fatal', 'error', 'late_ok_alive', 'late_ok_exited'])
def test_last_wait_checks_final_error_reply_without_extra_sleep_or_accepting_late_ok(tmp_path, phase, mode):
    box = tmp_path / 'lease'
    deadline = 15.0 if phase == 'start' else 5.0
    elapsed = 0.0
    exited = False
    commands: list[str] = []
    real_replace = Path.replace
    real_read = Path.read_text

    def watch_replace(path: Path, target: Path):
        result = real_replace(path, target)
        if target == box / 'command.json':
            commands.append(json.loads(real_read(target, encoding='utf-8'))['id'])
        return result

    def fake_sleep(delta: float) -> None:
        nonlocal elapsed, exited
        assert 0 < delta < 1 and elapsed < deadline
        wakeup = round(elapsed + delta + 0.001, 9)
        if wakeup >= deadline and mode != 'none':
            target_id = 'ready' if phase == 'start' else commands[0]
            if mode == 'fatal':
                _publish_reply(box, 'fatal', ok=False, error='native failure before deadline')
                exited = True
            elif mode == 'error':
                _publish_reply(box, target_id, ok=False, error='native failure before deadline')
                exited = True
            elif mode == 'late_ok_alive':
                _publish_reply(box, target_id, ok=True)
            elif mode == 'late_ok_exited':
                _publish_reply(box, target_id, ok=True)
                exited = True
        elapsed = wakeup

    class FakeProcess:
        def poll(self):
            return 1 if exited else None

        def terminate(self):
            nonlocal exited
            exited = True

        def wait(self, *args, **kwargs):
            return 1

    def fake_popen(*args, **kwargs):
        nonlocal box
        (box,) = (tmp_path / '.runtime/annotations').iterdir()
        return FakeProcess()

    if phase == 'command':
        box.mkdir()
        client = AnnotationHost.__new__(AnnotationHost)
        client.mailbox = box
        client.process = FakeProcess()
        client._lock = Lock()

    with (
        patch.object(host_module, 'desktop_host_executable', return_value=Path(__file__)),
        patch.object(host_module, 'desktop_host_env', return_value={}),
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher,
        patch.object(host_module, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=fake_sleep)),
        patch.object(Path, 'replace', watch_replace),
    ):
        with pytest.raises(RuntimeError) as exc_info:
            if phase == 'start':
                AnnotationHost(tmp_path)
            else:
                client.command({'action': 'ping'})

    assert (launcher.call_count, len(commands)) == ((1, 0) if phase == 'start' else (0, 1))
    if phase == 'command':
        client.close()
    assert not box.exists()

    message = str(exc_info.value)
    if mode in ('fatal', 'error'):
        assert 'native failure before deadline' in message
    elif mode == 'late_ok_exited':
        assert '进程已退出' in message
    else:
        assert '限定时间' in message
