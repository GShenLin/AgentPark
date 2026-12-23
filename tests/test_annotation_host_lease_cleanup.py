"""Offline tests for AnnotationHost protocol-scoped lease cleanup and startup error preservation."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.desktop_annotations import host as host_module
from src.desktop_annotations.host import AnnotationHost


def _make_closed_host(mailbox: Path) -> AnnotationHost:
    host = AnnotationHost.__new__(AnnotationHost)
    host.mailbox = mailbox
    host.process = SimpleNamespace(poll=lambda: 0)
    return host


@pytest.mark.parametrize(
    'filename',
    [
        'command.tmp',
        'command.json',
        'stop.tmp',
        'stop.json',
        'pause.tmp',
        'pause.json',
        'response-ready.tmp',
        'response-ready.json',
        'response-fatal.tmp',
        'response-fatal.json',
        f"response-{'a' * 32}.json",
        f"response-{'0123456789abcdef' * 2}.tmp",
    ],
)
def test_close_removes_exact_protocol_lease_files_and_is_idempotent(tmp_path, filename):
    lease = tmp_path / 'lease'
    lease.mkdir()
    (lease / filename).write_text('{"id":"ready","ok":true}', encoding='utf-8')
    host = _make_closed_host(lease)

    host.close()
    assert not lease.exists()

    # Repeated close stays idempotent after the lease directory is already gone.
    host.close()
    assert not lease.exists()


@pytest.mark.parametrize(
    'non_protocol_name',
    [
        'response-note.json',
        'response-backup.tmp',
        f"response-{'A' * 32}.tmp",
        f"response-{'A' * 32}.json",
        f"response-{'a' * 31}.json",
        f"response-{'a' * 33}.json",
        'response-ready.txt',
        'response-fatal.json.bak',
        'PAUSE.JSON',
        'stray.txt',
        'extra.json',
    ],
)
def test_close_preserves_non_protocol_files_and_surfaces_rmdir_error(tmp_path, non_protocol_name):
    lease = tmp_path / 'lease'
    lease.mkdir()
    protocol_file = lease / 'response-ready.tmp'
    protocol_file.write_text('protocol', encoding='utf-8')
    foreign = lease / non_protocol_name
    foreign.write_text('existing file', encoding='utf-8')
    host = _make_closed_host(lease)

    with pytest.raises(OSError):
        host.close()

    assert not protocol_file.exists()
    assert foreign.is_file()
    assert foreign.read_text(encoding='utf-8') == 'existing file'
    assert lease.is_dir()


@pytest.mark.parametrize(
    'dir_name',
    [
        'response-ready.tmp',
        'response-ready.json',
        'response-fatal.json',
        f"response-{'a' * 32}.json",
        'pause.json',
        'unexpected-subdir',
    ],
)
def test_close_never_deletes_directories_even_at_protocol_paths(tmp_path, dir_name):
    lease = tmp_path / 'lease'
    lease.mkdir()
    nested = lease / dir_name
    nested.mkdir()
    marker = nested / 'keep.txt'
    marker.write_text('keep', encoding='utf-8')
    host = _make_closed_host(lease)

    with pytest.raises(OSError):
        host.close()

    assert nested.is_dir()
    assert marker.read_text(encoding='utf-8') == 'keep'


def test_init_bootstrap_fatal_with_clean_mailbox_raises_original_error_and_removes_lease(tmp_path):
    created_leases: list[Path] = []

    def fake_popen(*args, **kwargs):
        (lease,) = (tmp_path / '.runtime/annotations').iterdir()
        created_leases.append(lease)
        payload = {'id': 'fatal', 'ok': False, 'error': 'probe bootstrap failed, clean mailbox'}
        (lease / 'response-fatal.json').write_text(json.dumps(payload), encoding='utf-8')
        return SimpleNamespace(poll=lambda: 1)

    with (
        patch.object(host_module, 'desktop_host_executable', return_value=Path(__file__)),
        patch.object(host_module, 'desktop_host_env', return_value={}),
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher,
    ):
        with pytest.raises(RuntimeError, match='probe bootstrap failed, clean mailbox') as exc_info:
            AnnotationHost(tmp_path)

    launcher.assert_called_once()
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert len(created_leases) == 1
    assert not created_leases[0].exists()


@pytest.mark.parametrize('blocked_suffix', ['tmp', 'json'])
def test_init_bootstrap_fatal_with_blocked_ready_dir_preserves_both_errors_and_dir(tmp_path, blocked_suffix):
    created_leases: list[Path] = []
    startup_reason = f'probe bootstrap failed, unable to publish response-ready.{blocked_suffix}'

    def fake_popen(*args, **kwargs):
        (lease,) = (tmp_path / '.runtime/annotations').iterdir()
        created_leases.append(lease)
        blocker = lease / f'response-ready.{blocked_suffix}'
        blocker.mkdir()
        (blocker / 'keep.txt').write_text('do not delete', encoding='utf-8')
        payload = {'id': 'fatal', 'ok': False, 'error': startup_reason}
        (lease / 'response-fatal.json').write_text(json.dumps(payload), encoding='utf-8')
        return SimpleNamespace(poll=lambda: 1)

    with (
        patch.object(host_module, 'desktop_host_executable', return_value=Path(__file__)),
        patch.object(host_module, 'desktop_host_env', return_value={}),
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher,
    ):
        with pytest.raises(RuntimeError) as exc_info:
            AnnotationHost(tmp_path)

    launcher.assert_called_once()
    exc = exc_info.value
    assert startup_reason in str(exc)
    assert '桌面标注清理失败' in str(exc)
    assert isinstance(exc.__cause__, OSError)
    assert isinstance(exc.__cause__.__context__, RuntimeError)
    assert startup_reason in str(exc.__cause__.__context__)

    lease = created_leases[0]
    blocker = lease / f'response-ready.{blocked_suffix}'
    assert blocker.is_dir()
    assert (blocker / 'keep.txt').read_text(encoding='utf-8') == 'do not delete'
    assert not (lease / 'response-fatal.json').exists()


def test_init_bootstrap_fatal_with_foreign_response_file_preserves_file_and_both_errors(tmp_path):
    created_leases: list[Path] = []
    startup_reason = 'probe bootstrap failed with stray response file'

    def fake_popen(*args, **kwargs):
        (lease,) = (tmp_path / '.runtime/annotations').iterdir()
        created_leases.append(lease)
        (lease / 'response-note.json').write_text('foreign note', encoding='utf-8')
        payload = {'id': 'fatal', 'ok': False, 'error': startup_reason}
        (lease / 'response-fatal.json').write_text(json.dumps(payload), encoding='utf-8')
        return SimpleNamespace(poll=lambda: 1)

    with (
        patch.object(host_module, 'desktop_host_executable', return_value=Path(__file__)),
        patch.object(host_module, 'desktop_host_env', return_value={}),
        patch.object(host_module.subprocess, 'Popen', side_effect=fake_popen) as launcher,
    ):
        with pytest.raises(RuntimeError) as exc_info:
            AnnotationHost(tmp_path)

    launcher.assert_called_once()
    exc = exc_info.value
    assert startup_reason in str(exc)
    assert '桌面标注清理失败' in str(exc)
    assert isinstance(exc.__cause__, OSError)
    assert isinstance(exc.__cause__.__context__, RuntimeError)

    lease = created_leases[0]
    assert (lease / 'response-note.json').read_text(encoding='utf-8') == 'foreign note'
    assert not (lease / 'response-fatal.json').exists()
