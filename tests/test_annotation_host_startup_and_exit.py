"""Deterministic offline tests for AnnotationHost startup interrupts, post-exit replies, and init lease cleanup."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.desktop_annotations import host as host_module
from src.desktop_annotations.host import AnnotationHost


def _prepare_stub_executable(root: Path) -> Path:
    executable = host_module.desktop_host_executable(root)
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    return executable


def _publish_reply(lease: Path, reply_id: str, payload: dict) -> None:
    pending = lease / f'response-{reply_id}.tmp'
    pending.write_text(json.dumps(payload), encoding='utf-8')
    pending.replace(lease / f'response-{reply_id}.json')


@pytest.mark.parametrize(
    ('kind', 'arg'),
    [
        (KeyboardInterrupt, 'abort startup'),
        (SystemExit, 'abort startup'),
        (SystemExit, 2),
    ],
)
@pytest.mark.parametrize('blocked', [False, True])
def test_init_preserves_interrupt_object_and_cleanup_note(tmp_path, kind, arg, blocked):
    _prepare_stub_executable(tmp_path)
    leases = tmp_path / '.runtime/annotations'
    interrupt = kind(arg)

    def fake_popen(*args, **kwargs):
        (lease,) = leases.iterdir()
        if blocked:
            (lease / 'foreign.txt').write_text('keep', encoding='utf-8')
        return SimpleNamespace(poll=lambda: 0)

    with (
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher,
        patch.object(AnnotationHost, '_receive', side_effect=interrupt),
    ):
        with pytest.raises(kind) as exc_info:
            AnnotationHost(tmp_path)

    launcher.assert_called_once()
    exc = exc_info.value
    assert exc is interrupt
    if kind is SystemExit:
        assert exc.code == arg
    left = list(leases.iterdir())
    if blocked:
        notes = getattr(exc, '__notes__', [])
        assert len(notes) == 1
        assert '桌面标注清理失败' in notes[0]
        assert isinstance(exc.__cause__, OSError)
        assert len(left) == 1
        assert (left[0] / 'foreign.txt').read_text(encoding='utf-8') == 'keep'
    else:
        assert getattr(exc, '__notes__', []) == []
        assert exc.__cause__ is None
        assert left == []


@pytest.mark.parametrize(
    'scenario',
    ['published-early', 'publish-on-exit', 'publish-on-exit-blocked', 'exit-no-reply', 'exited-after-ok-ready'],
)
def test_init_startup_exit_reply_boundaries(tmp_path, scenario):
    _prepare_stub_executable(tmp_path)
    leases = tmp_path / '.runtime/annotations'
    failure = 'bootstrap failed in native setup'

    class StubProcess:
        def __init__(self, mailbox: Path) -> None:
            self.mailbox = mailbox
            self.published = False

        def poll(self):
            if scenario.startswith('publish-on-exit') and not self.published:
                _publish_reply(self.mailbox, 'fatal', {'id': 'fatal', 'ok': False, 'error': failure})
                self.published = True
            return 1

    def fake_popen(*args, **kwargs):
        (lease,) = leases.iterdir()
        if scenario.endswith('-blocked'):
            (lease / 'foreign.txt').write_text('keep', encoding='utf-8')
        if scenario == 'published-early':
            _publish_reply(lease, 'fatal', {'id': 'fatal', 'ok': False, 'error': failure})
        elif scenario == 'exited-after-ok-ready':
            _publish_reply(lease, 'ready', {'id': 'ready', 'ok': True, 'displays': []})
        return StubProcess(lease)

    with patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher:
        with pytest.raises(RuntimeError) as exc_info:
            AnnotationHost(tmp_path)

    launcher.assert_called_once()
    message = str(exc_info.value)
    left = list(leases.iterdir())
    if scenario.endswith('-blocked'):
        assert failure in message
        assert '桌面标注清理失败' in message
        assert len(left) == 1
        assert (left[0] / 'foreign.txt').read_text(encoding='utf-8') == 'keep'
    else:
        assert left == []
        if scenario in ('published-early', 'publish-on-exit'):
            assert failure in message
        else:
            assert failure not in message
            assert '进程已退出' in message


@pytest.mark.parametrize(
    'mode',
    ['normal-error', 'fatal-before-read', 'fatal-on-exit', 'error-on-exit', 'ok-on-exited', 'no-reply'],
)
def test_command_post_exit_reply_consumption_without_resending(tmp_path, mode):
    box = tmp_path / 'lease'
    box.mkdir()
    client = AnnotationHost.__new__(AnnotationHost)
    client._lock = threading.Lock()
    client.mailbox = box
    commands: list[dict] = []
    real_replace = Path.replace
    reason = 'cannot publish response for original command'

    def observe_replace(path: Path, target: Path):
        res = real_replace(path, target)
        if target == box / 'command.json':
            commands.append(json.loads(target.read_text(encoding='utf-8')))
            if mode == 'normal-error':
                _publish_reply(box, commands[-1]['id'], {'id': commands[-1]['id'], 'ok': False, 'error': reason})
            elif mode == 'fatal-before-read':
                _publish_reply(box, 'fatal', {'id': 'fatal', 'ok': False, 'error': reason})
            elif mode == 'ok-on-exited':
                _publish_reply(box, commands[-1]['id'], {'id': commands[-1]['id'], 'ok': True})
        return res

    class Peer:
        def poll(self):
            if mode == 'fatal-on-exit' and commands and not (box / 'response-fatal.json').exists():
                _publish_reply(box, 'fatal', {'id': 'fatal', 'ok': False, 'error': reason})
            elif mode == 'error-on-exit' and commands:
                cmd_id = commands[-1]['id']
                if not (box / f'response-{cmd_id}.json').exists():
                    _publish_reply(box, cmd_id, {'id': cmd_id, 'ok': False, 'error': reason})
            return 1 if commands else None

    client.process = Peer()
    try:
        with patch.object(Path, 'replace', observe_replace):
            with pytest.raises(RuntimeError) as exc_info:
                client.command({'action': 'ping'})
        assert len(commands) == 1
        if mode in ('ok-on-exited', 'no-reply'):
            assert '进程已退出' in str(exc_info.value)
            assert reason not in str(exc_info.value)
        else:
            assert reason in str(exc_info.value)
    finally:
        client.close()
        assert not box.exists()


def test_command_live_transient_permission_error_retries_read_once_sent(tmp_path):
    box = tmp_path / 'lease'
    box.mkdir()
    client = AnnotationHost.__new__(AnnotationHost)
    client._lock = threading.Lock()
    client.mailbox = box
    client.process = SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda timeout=None: 0)
    commands: list[dict] = []
    real_replace = Path.replace
    real_read_text = Path.read_text
    read_attempts = 0

    def observe_replace(path: Path, target: Path):
        res = real_replace(path, target)
        if target == box / 'command.json':
            cmd = json.loads(target.read_text(encoding='utf-8'))
            commands.append(cmd)
            _publish_reply(box, cmd['id'], {'id': cmd['id'], 'ok': True, 'hud_visible': True})
        return res

    def flaky_read(path: Path, *args, **kwargs):
        nonlocal read_attempts
        if path.name.startswith('response-'):
            read_attempts += 1
            if read_attempts == 1:
                raise PermissionError('transient lock')
        return real_read_text(path, *args, **kwargs)

    try:
        with patch.object(Path, 'replace', observe_replace), patch.object(Path, 'read_text', flaky_read):
            reply = client.command({'action': 'ping'})
        assert reply['ok'] is True
        assert len(commands) == 1
        assert read_attempts == 2
    finally:
        client.close()
        assert not box.exists()


def test_init_cleans_created_lease_on_log_open_and_popen_failure_without_touching_sibling(tmp_path):
    _prepare_stub_executable(tmp_path)
    leases = tmp_path / '.runtime/annotations'
    sibling = leases / ('b' * 32)
    sibling.mkdir(parents=True)
    (sibling / 'pause.json').write_text('{"id":"other-1"}', encoding='utf-8')

    # Case 1: log open fails because log path is a directory.
    log_dir = tmp_path / '.runtime/desktop-annotations.log'
    log_dir.mkdir(parents=True)
    with patch.object(host_module.subprocess, 'Popen') as launcher:
        with pytest.raises(PermissionError) as log_exc:
            AnnotationHost(tmp_path)
    launcher.assert_not_called()
    assert 'desktop-annotations.log' in str(log_exc.value)
    assert list(leases.iterdir()) == [sibling]
    assert (sibling / 'pause.json').read_text(encoding='utf-8') == '{"id":"other-1"}'
    log_dir.rmdir()

    # Case 2: Popen raises on an empty lease -> preserves exact exception object and removes lease.
    launch_error = PermissionError('process creation refused')
    with patch.object(host_module.subprocess, 'Popen', side_effect=launch_error) as launcher:
        with pytest.raises(PermissionError) as popen_exc:
            AnnotationHost(tmp_path)
    launcher.assert_called_once()
    assert popen_exc.value is launch_error
    assert list(leases.iterdir()) == [sibling]

    # Case 3: Popen raises after foreign file appears in created lease -> reports both errors, keeps foreign file.
    def popen_with_foreign(*args, **kwargs):
        created = [p for p in leases.iterdir() if p != sibling]
        assert len(created) == 1
        (created[0] / 'foreign.txt').write_text('keep', encoding='utf-8')
        raise launch_error

    with patch.object(host_module.subprocess, 'Popen', side_effect=popen_with_foreign) as launcher:
        with pytest.raises(RuntimeError) as blocked_exc:
            AnnotationHost(tmp_path)
    launcher.assert_called_once()
    assert 'process creation refused' in str(blocked_exc.value)
    assert '桌面标注清理失败' in str(blocked_exc.value)
    assert isinstance(blocked_exc.value.__cause__, OSError)
    remaining = [p for p in leases.iterdir() if p != sibling]
    assert len(remaining) == 1
    assert (remaining[0] / 'foreign.txt').read_text(encoding='utf-8') == 'keep'
    assert (sibling / 'pause.json').read_text(encoding='utf-8') == '{"id":"other-1"}'


def test_init_existing_lease_dir_collision_does_not_clean_preexisting_directory(tmp_path):
    _prepare_stub_executable(tmp_path)
    colliding_id = 'c' * 32
    existing = tmp_path / '.runtime/annotations' / colliding_id
    existing.mkdir(parents=True)
    (existing / 'pause.json').write_text('{"id":"preexisting"}', encoding='utf-8')
    (existing / 'keep.txt').write_text('owner data', encoding='utf-8')

    with (
        patch.object(host_module.uuid, 'uuid4', return_value=SimpleNamespace(hex=colliding_id)),
        patch.object(host_module.subprocess, 'Popen') as launcher,
    ):
        with pytest.raises(FileExistsError):
            AnnotationHost(tmp_path)

    launcher.assert_not_called()
    assert existing.is_dir()
    assert (existing / 'pause.json').read_text(encoding='utf-8') == '{"id":"preexisting"}'
    assert (existing / 'keep.txt').read_text(encoding='utf-8') == 'owner data'
