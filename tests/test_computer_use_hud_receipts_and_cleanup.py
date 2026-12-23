"""Offline tests for HUD receipt validation, shared handoff isolation, and lease mailbox cleanup."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.session_hud import DirectDesktopSessionManager
from src.desktop_annotations.host import AnnotationHost


def test_live_action_and_sequence_callbacks_publish_text_and_step():
    hud = DesktopOverlayHud()
    hud._visible = True
    hud.on_action_start({'method': 'live', 'window': {'title': 'Demo'}, 'total_steps': 3})
    assert hud._pending['text'] == '正在操作 Demo (live)'
    assert hud._pending['step'] == '0/3'
    hud.on_sequence_step({'step_index': 1, 'total_steps': 3, 'step': {'action': 'wait'}})
    assert hud._pending['text'] == '正在执行桌面序列 · wait'
    assert hud._pending['step'] == '2/3'
    hud.on_action_start({'method': 'live'})
    assert hud._pending['step'] == ''


def _make_closed_host(mailbox):
    host = AnnotationHost.__new__(AnnotationHost)
    host.mailbox = mailbox
    host.process = SimpleNamespace(poll=lambda: 0)
    return host


@pytest.mark.parametrize(
    'filename',
    [
        'pause.json',
        'pause.tmp',
        'stop.json',
        'stop.tmp',
        'command.json',
        'command.tmp',
        'response-ready.json',
        'response-ready.tmp',
        'response-0123456789abcdef0123456789abcdef.json',
        'response-0123456789abcdef0123456789abcdef.tmp',
    ],
)
def test_annotation_host_close_removes_known_lease_files_and_is_idempotent(tmp_path, filename):
    mailbox = tmp_path / 'lease'
    mailbox.mkdir()
    (mailbox / filename).write_text('{"id":"1-1","ok":true}', encoding='utf-8')
    host = _make_closed_host(mailbox)

    host.close()
    assert not mailbox.exists()

    # Second close must be a safe idempotent no-op.
    host.close()
    assert not mailbox.exists()


@pytest.mark.parametrize('unknown_name', ['stray.txt', 'extra.json', 'response-note.txt'])
def test_annotation_host_close_preserves_unknown_file_and_surfaces_error(tmp_path, unknown_name):
    mailbox = tmp_path / 'lease'
    mailbox.mkdir()
    (mailbox / 'pause.json').write_text('{"id":"1-1","reason":"hud_pause_button"}', encoding='utf-8')
    unknown = mailbox / unknown_name
    unknown.write_text('keep me', encoding='utf-8')
    host = _make_closed_host(mailbox)

    with pytest.raises(OSError):
        host.close()

    assert not (mailbox / 'pause.json').exists()
    assert unknown.is_file()
    assert unknown.read_text(encoding='utf-8') == 'keep me'


@pytest.mark.parametrize('dir_name', ['unexpected-subdir', 'pause.json', 'response-1234.json'])
def test_annotation_host_close_never_recursively_deletes_directories(tmp_path, dir_name):
    mailbox = tmp_path / 'lease'
    mailbox.mkdir()
    nested = mailbox / dir_name
    nested.mkdir()
    marker = nested / 'keep.txt'
    marker.write_text('do not delete', encoding='utf-8')
    host = _make_closed_host(mailbox)

    with pytest.raises(OSError):
        host.close()

    assert nested.is_dir()
    assert marker.read_text(encoding='utf-8') == 'do not delete'


@pytest.mark.parametrize(
    ('reply', 'should_raise', 'expected_active'),
    [
        (None, True, False),
        ({'ok': True, 'hud_visible': False}, False, False),
        ({'ok': True}, False, False),
        ({'ok': False, 'hud_visible': True, 'error': 'denied'}, False, False),
        ({'hud_visible': True}, False, False),
        ('not-a-dict', False, False),
        ({'ok': True, 'hud_visible': True}, False, True),
    ],
)
def test_optional_cold_start_requires_explicit_visible_confirmation(tmp_path, reply, should_raise, expected_active):
    command = Mock(side_effect=RuntimeError('host rejected')) if should_raise else Mock(return_value=reply)
    host = SimpleNamespace(mailbox=tmp_path, command=command, close=Mock())
    hud = DesktopOverlayHud(host_factory=lambda: host)
    token = HumanInterruptToken()
    try:
        started = hud.start(token, required=False)
        assert started is expected_active
        assert hud.is_active_for(token) is expected_active
        assert not token.is_triggered
        if not expected_active:
            assert token._pause_callbacks == []
    finally:
        hud.close()


@pytest.mark.parametrize(
    ('reply', 'exc_message'),
    [
        (None, 'host declined'),
        ({'ok': True, 'hud_visible': False}, 'not visible'),
        ({'ok': True}, 'not visible'),
        ({'ok': False, 'hud_visible': True, 'error': 'acl blocked'}, 'acl blocked'),
        ({'hud_visible': True}, 'not acknowledged'),
    ],
)
def test_required_cold_start_preserves_error_and_leaves_no_pause_callback(tmp_path, reply, exc_message):
    if reply is None:
        command = Mock(side_effect=RuntimeError('host declined'))
    else:
        command = Mock(return_value=reply)
    host = SimpleNamespace(mailbox=tmp_path, command=command, close=Mock())
    hud = DesktopOverlayHud(host_factory=lambda: host)
    token = HumanInterruptToken()
    try:
        with pytest.raises(RuntimeError, match=exc_message):
            hud.start(token, required=True)
        assert not hud.is_active_for(token)
        assert token._pause_callbacks == []
    finally:
        hud.close()


@pytest.mark.parametrize('required', [True, False])
@pytest.mark.parametrize('failure_mode', ['raised', 'hidden', 'missing_hud_visible'])
def test_shared_handoff_failure_clears_activation_and_recovers_on_retry(tmp_path, required, failure_mode):
    host = SimpleNamespace(
        mailbox=tmp_path,
        command=Mock(return_value={'ok': True, 'hud_visible': True}),
        close=Mock(),
    )
    hud = DesktopOverlayHud(host_factory=lambda: host)
    old_token = HumanInterruptToken()
    new_token = HumanInterruptToken()
    retry_token = HumanInterruptToken()
    try:
        assert hud.start(old_token, required=True)
        assert hud.is_active_for(old_token)

        if failure_mode == 'raised':
            host.command.side_effect = RuntimeError('handoff rejected')
        elif failure_mode == 'hidden':
            host.command.return_value = {'ok': True, 'hud_visible': False}
        else:
            host.command.return_value = {'ok': True}

        if required:
            match = 'handoff rejected' if failure_mode == 'raised' else 'not visible'
            with pytest.raises(RuntimeError, match=match):
                hud.start(new_token, required=True)
        else:
            assert hud.start(new_token, required=False) is False

        assert not hud.is_active_for(new_token)
        assert not hud.is_active_for(old_token)
        assert old_token._pause_callbacks == []
        assert new_token._pause_callbacks == []
        assert not new_token.is_triggered

        # Pausing failed/previous tokens must not queue any update or trigger commands.
        calls_before_pause = host.command.call_count
        old_token.pause('single_escape')
        new_token.pause('single_escape')
        assert host.command.call_count == calls_before_pause

        # Subsequent retry once host recovers works normally.
        host.command.side_effect = None
        host.command.return_value = {'ok': True, 'hud_visible': True}
        assert hud.start(retry_token, required=required) is True
        assert hud.is_active_for(retry_token)
    finally:
        hud.close()


def test_direct_session_optional_failure_and_async_rejection_recover_without_interrupting(tmp_path):
    state = {'mode': 'reject_start'}
    update_failed = threading.Event()

    def command(payload):
        if state['mode'] == 'reject_start':
            raise RuntimeError('transient host error')
        if state['mode'] == 'reject_update' and '等待下一步' in str(payload.get('text', '')):
            update_failed.set()
            return {'ok': True, 'hud_visible': False}
        return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

    host = SimpleNamespace(mailbox=tmp_path, command=command, close=Mock())
    hud = DesktopOverlayHud(host_factory=lambda: host)
    mgr = DirectDesktopSessionManager(idle_timeout_sec=5.0, hud_factory=lambda: hud, enabled=lambda: True)
    try:
        # First optional call fails HUD start, yet ordinary call succeeds cleanly.
        with mgr.call_scope('owner1', 'get_window_state', None, enable_os_hooks=False) as (tok1, _, _):
            assert tok1 is not None
            assert not tok1.is_triggered
            assert not hud.is_active_for(tok1)

        # Next call retries and activates HUD once host confirms visibility.
        state['mode'] = 'reject_update'
        with mgr.call_scope('owner1', 'click', None, enable_os_hooks=False) as (tok2, _, _):
            assert tok2 is tok1
            assert hud.is_active_for(tok2)

        # Idle "等待下一步" async update returned hud_visible=False -> deactivated without triggering token.
        assert update_failed.wait(1.0)
        with hud._updates:
            assert hud._updates.wait_for(lambda: not hud._writing, timeout=1.0)
        assert not tok1.is_triggered
        assert not hud.is_active_for(tok1)
        assert tok1._pause_callbacks == []

        # Following call automatically retries and re-activates HUD.
        state['mode'] = 'ok'
        with mgr.call_scope('owner1', 'press_key', None, enable_os_hooks=False) as (tok3, _, _):
            assert tok3 is tok1
            assert hud.is_active_for(tok3)
    finally:
        mgr.close('owner1', keep_hud=False)
        hud.close()


def test_stale_inflight_failure_and_pending_updates_do_not_cancel_or_hide_new_owner(tmp_path):
    in_old_update = threading.Event()
    release_old_update = threading.Event()
    seen = []

    def command(payload):
        text = str(payload.get('text', ''))
        seen.append((payload.get('visible'), text, payload.get('paused')))
        if text == 'old-slow':
            in_old_update.set()
            assert release_old_update.wait(2.0)
            raise RuntimeError('old update boom')
        return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

    host = SimpleNamespace(mailbox=tmp_path, command=command, close=Mock())
    hud = DesktopOverlayHud(host_factory=lambda: host)
    old_token = HumanInterruptToken()
    new_token = HumanInterruptToken()
    try:
        assert hud.start(old_token, label='old-start', required=True)
        captured_old_callback = old_token._pause_callbacks[0]

        hud.update_status('old-slow', token=old_token)
        assert in_old_update.wait(1.0)
        # Queue a stale pending update behind the slow in-flight one.
        hud.update_status('old-pending-should-drop', token=old_token)

        handoff_result = []

        def handoff():
            handoff_result.append(hud.start(new_token, label='new-start', required=True))

        t = threading.Thread(target=handoff, daemon=True)
        t.start()
        # Give handoff thread a moment to detach old_token and wait on in-flight writer.
        deadline = time.monotonic() + 1.0
        while hud.is_active_for(old_token) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not hud.is_active_for(old_token)

        release_old_update.set()
        t.join(timeout=2.0)
        assert handoff_result == [True]
        assert hud.is_active_for(new_token)
        assert not new_token.is_triggered
        assert not old_token.is_triggered

        # Stale callbacks and operations from old_token must never affect new_token.
        captured_old_callback(True)
        hud.update_status('old-late', token=old_token)
        hud.hide(token=old_token)
        assert hud.is_active_for(new_token)

        texts = [text for _, text, _ in seen]
        assert 'old-pending-should-drop' not in texts
        assert 'old-late' not in texts
        assert all(visible is True for visible, _, _ in seen)
    finally:
        release_old_update.set()
        hud.close()


def test_stale_hide_waiting_on_writer_cannot_hide_newer_owner(tmp_path):
    in_old_update = threading.Event()
    release_old_update = threading.Event()
    commands = []

    def command(payload):
        commands.append(dict(payload))
        if payload.get('text') == 'old-slow':
            in_old_update.set()
            assert release_old_update.wait(2.0)
        return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

    host = SimpleNamespace(mailbox=tmp_path, command=command, close=Mock())
    hud = DesktopOverlayHud(host_factory=lambda: host)
    old_token = HumanInterruptToken()
    new_token = HumanInterruptToken()
    try:
        assert hud.start(old_token, label='old-start', required=True)
        hud.update_status('old-slow', token=old_token)
        assert in_old_update.wait(1.0)

        hide_thread = threading.Thread(target=lambda: hud.hide(token=old_token), daemon=True)
        hide_thread.start()
        deadline = time.monotonic() + 1.0
        while hud.is_active_for(old_token) and time.monotonic() < deadline:
            time.sleep(0.005)

        start_results = []
        start_thread = threading.Thread(
            target=lambda: start_results.append(hud.start(new_token, label='new-start', required=True)),
            daemon=True,
        )
        start_thread.start()
        time.sleep(0.03)

        release_old_update.set()
        hide_thread.join(timeout=2.0)
        start_thread.join(timeout=2.0)

        assert start_results == [True]
        assert hud.is_active_for(new_token)
        assert not any(cmd.get('visible') is False for cmd in commands)
    finally:
        release_old_update.set()
        hud.close()


def test_required_running_update_rejection_triggers_guard_failed_and_deactivates(tmp_path):
    rejected = threading.Event()

    def command(payload):
        if payload.get('text') == 'drop-visibility':
            rejected.set()
            return {'ok': True}
        return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

    host = SimpleNamespace(mailbox=tmp_path, command=command, close=Mock())
    hud = DesktopOverlayHud(host_factory=lambda: host)
    token = HumanInterruptToken()
    try:
        assert hud.start(token, label='active', required=True)
        hud.update_status('drop-visibility', token=token)
        assert rejected.wait(1.0)
        deadline = time.monotonic() + 1.0
        while not token.is_triggered and time.monotonic() < deadline:
            time.sleep(0.005)
        assert token.is_triggered
        assert token.reason == 'guard_failed'
        assert not hud.is_active_for(token)
        assert token._pause_callbacks == []
    finally:
        hud.close()
