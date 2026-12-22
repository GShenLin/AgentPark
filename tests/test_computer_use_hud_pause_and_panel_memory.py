"""Tests for anti-backpack-loop panel memory, single-Esc pause/resume, HUD pause control, and always-on direct HUD."""
from __future__ import annotations

import json
import threading
import time

import pytest

from src.computer_use.fast_actor.learning import navigation
from src.computer_use.fast_actor.learning.mission_evidence import Availability, MissionEvidence
from src.computer_use.human_guard import (
    HumanInterruptToken,
    HumanOverrideDetector,
    HumanOverrideInterrupt,
)
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.session_hud import DirectDesktopSessionManager
from src.computer_use.windows_input import AGENTPARK_INPUT_SIGNATURE


def test_mission_evidence_tracks_unproductive_panel_inspections_and_clears_on_progress_or_denial():
    evidence = MissionEvidence(previous=None)

    # Opening backpack/menu with maintenance effect records persistent negative memory.
    evidence.record(
        {
            'before': 1, 'after': 2, 'place': '背包界面', 'effect': 'maintenance',
            'credited': False, 'milestone': '', 'limitation': '', 'controls': ['i'],
            'evidence': '打开背包无可用道具后关闭',
        },
        objective=None,
    )
    snap = evidence.snapshot()
    assert len(snap.inspected_panels) == 1
    assert snap.inspected_panels[0]['panel'] == '背包界面'
    assert snap.inspected_panels[0]['controls'] == ['i']

    # Survives multiple subsequent non-milestone frames (unlike trace[-3:]).
    for idx in range(3, 9):
        evidence.record(
            {
                'before': idx - 1, 'after': idx, 'place': '森林小路', 'effect': 'view_only',
                'credited': False, 'milestone': '', 'limitation': '', 'controls': ['move_relative'],
                'evidence': '转动视角寻找路径',
            },
            objective=None,
        )
    assert len(evidence.snapshot().inspected_panels) == 1

    # Clears when an explicit limitation/missing-item denial appears.
    evidence.record(
        {
            'before': 8, 'after': 9, 'place': '伐木点', 'effect': 'obstructed',
            'credited': False, 'milestone': '', 'limitation': '需要装备伐木斧',
            'controls': ['f'], 'evidence': '提示未装备工具',
        },
        objective=None,
    )
    assert evidence.snapshot().inspected_panels == ()

    # Re-record and verify verified_action / unavailable availability also clears it.
    evidence.record(
        {
            'before': 9, 'after': 10, 'place': 'Inventory Menu', 'effect': 'maintenance',
            'credited': False, 'milestone': '', 'limitation': '', 'controls': ['b'],
            'evidence': 'Checked inventory panel',
        },
        objective=None,
    )
    assert len(evidence.snapshot().inspected_panels) == 1
    evidence.record(
        {
            'before': 10, 'after': 11, 'place': '村庄广场', 'effect': 'verified_action',
            'credited': True, 'milestone': '采集木材 1/2', 'limitation': '', 'controls': ['f'],
            'evidence': '获得木材',
        },
        objective=None,
    )
    assert evidence.snapshot().inspected_panels == ()

    # Re-record and verify availability unavailable clears it.
    evidence.record(
        {
            'before': 11, 'after': 12, 'place': '装备菜单', 'effect': 'maintenance',
            'credited': False, 'milestone': '', 'limitation': '', 'controls': ['i'],
            'evidence': '查看装备栏无变化',
        },
        objective=None,
    )
    assert len(evidence.snapshot().inspected_panels) == 1
    evidence.record(
        {
            'before': 12, 'after': 13, 'place': '矿点', 'effect': 'unchanged',
            'credited': False, 'milestone': '', 'limitation': '', 'controls': ['f'],
            'evidence': '矿镐不可用',
        },
        objective=None,
        availability=Availability(subject='矿镐', state='unavailable', indicator='需装备矿镐'),
    )
    assert evidence.snapshot().inspected_panels == ()


def test_navigation_instructions_prefer_in_world_probes_over_menu_checking():
    assert 'prefer in-world evidence' in navigation.INSTRUCTIONS
    assert 'explicit on-screen denial' in navigation.INSTRUCTIONS


def test_single_escape_pauses_and_resumes_while_double_escape_always_stops():
    token = HumanInterruptToken()
    detector = HumanOverrideDetector(token, double_escape_window_sec=0.12, deferred_resume=True)
    try:
        # Agent-injected Esc never pauses or stops.
        assert not detector.on_key_down(0x1B, AGENTPARK_INPUT_SIGNATURE, True, 1.0)
        assert not token.is_paused and not token.is_triggered

        # First human Esc pauses immediately.
        assert not detector.on_key_down(0x1B, 0, False, 2.0)
        assert token.is_paused and not token.is_triggered

        # Second human Esc outside double-Esc window schedules deferred resume.
        assert not detector.on_key_down(0x1B, 0, False, 2.5)
        time.sleep(0.18)
        assert not token.is_paused and not token.is_triggered

        # Pause again, then press Double-Esc while paused -> escalates straight to stop without resuming!
        assert not detector.on_key_down(0x1B, 0, False, 3.0)
        assert token.is_paused
        assert not detector.on_key_down(0x1B, 0, False, 3.5)
        assert detector.on_key_down(0x1B, 0, False, 3.58)
        assert token.is_triggered and token.reason == 'double_escape'
        assert not token.is_paused
    finally:
        detector.close()


def test_token_wait_if_paused_blocks_until_resume_or_raises_on_stop():
    token = HumanInterruptToken()
    token.pause('single_escape')
    resumed = threading.Event()

    def worker():
        token.wait_if_paused()
        resumed.set()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    time.sleep(0.06)
    assert not resumed.is_set()
    token.resume()
    t.join(timeout=1.0)
    assert resumed.is_set()

    # Double-Esc stop while paused unblocks immediately with HumanOverrideInterrupt.
    token.pause('single_escape')
    errors = []

    def stop_worker():
        try:
            token.wait_if_paused()
        except HumanOverrideInterrupt as exc:
            errors.append(exc.reason)

    t2 = threading.Thread(target=stop_worker, daemon=True)
    t2.start()
    time.sleep(0.05)
    token.trigger('double_escape', 'stop')
    t2.join(timeout=1.0)
    assert errors == ['double_escape']


def test_hud_pause_mailbox_toggles_pause_and_updates_hud_state(tmp_path):
    class FakeHost:
        def __init__(self, mailbox):
            self.mailbox = mailbox
            self.commands = []
            self.closed = False

        def command(self, payload):
            self.commands.append(payload)
            return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

        def close(self):
            self.closed = True

    host = FakeHost(tmp_path)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    token = HumanInterruptToken()
    assert hud.start(token, label='测试控制')
    try:
        (tmp_path / 'pause.json').write_text(
            json.dumps({'id': 'pause-1', 'reason': 'hud_pause_button'}), encoding='utf-8'
        )
        deadline = time.monotonic() + 0.6
        while not token.is_paused and time.monotonic() < deadline:
            time.sleep(0.01)
        assert token.is_paused

        deadline = time.monotonic() + 0.6
        while not any(cmd.get('paused') is True for cmd in host.commands) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert any(cmd.get('paused') is True for cmd in host.commands)

        (tmp_path / 'pause.json').write_text(
            json.dumps({'id': 'pause-2', 'reason': 'hud_pause_button'}), encoding='utf-8'
        )
        deadline = time.monotonic() + 0.6
        while token.is_paused and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not token.is_paused
    finally:
        hud.close()


def test_direct_session_manager_keeps_hud_alive_and_enforces_pause_and_stop(tmp_path):
    class FakeHost:
        def __init__(self, mailbox):
            self.mailbox = mailbox
            self.commands = []

        def command(self, payload):
            self.commands.append(payload)
            return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

        def close(self):
            pass

    host = FakeHost(tmp_path)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    mgr = DirectDesktopSessionManager(
        idle_timeout_sec=5.0,
        hud_factory=lambda: hud,
        enabled=lambda: True,
    )
    try:
        # Sequential direct calls reuse one visible HUD without hiding between calls.
        with mgr.call_scope('owner1', 'get_window_state', None, enable_os_hooks=False) as (tok1, _, _):
            assert tok1 is not None
        with mgr.call_scope('owner1', 'click', None, enable_os_hooks=False) as (tok2, _, _):
            assert tok2 is tok1
        assert not any(cmd.get('visible') is False for cmd in host.commands)

        # Single-Esc pause between calls holds the next call until resumed.
        tok1.pause('single_escape')
        entered = threading.Event()

        def next_call():
            with mgr.call_scope('owner1', 'press_key', None, enable_os_hooks=False):
                entered.set()

        t = threading.Thread(target=next_call, daemon=True)
        t.start()
        time.sleep(0.06)
        assert not entered.is_set()
        tok1.resume()
        t.join(timeout=1.0)
        assert entered.is_set()

        # Double-Esc triggered during thinking gap immediately hides HUD and rejects next call.
        tok1.trigger('double_escape', 'User double-pressed Esc.')
        deadline = time.monotonic() + 0.5
        while not any(cmd.get('visible') is False for cmd in host.commands) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert any(cmd.get('visible') is False for cmd in host.commands)

        with pytest.raises(HumanOverrideInterrupt) as exc_info:
            with mgr.call_scope('owner1', 'click', None, enable_os_hooks=False):
                pass
        assert exc_info.value.reason == 'double_escape'
    finally:
        mgr.close('owner1', keep_hud=False)
        hud.close()


def test_shared_hud_stale_owner_idle_expire_does_not_clobber_active_owner(tmp_path):
    class FakeHost:
        def __init__(self, mailbox):
            self.mailbox = mailbox
            self.commands = []

        def command(self, payload):
            self.commands.append(payload)
            return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

        def close(self):
            pass

    host = FakeHost(tmp_path)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    mgr = DirectDesktopSessionManager(
        idle_timeout_sec=0.08,
        hud_factory=lambda: hud,
        enabled=lambda: True,
    )
    try:
        with mgr.call_scope('owner1', 'get_window_state', None, enable_os_hooks=False):
            pass

        # Owner2 takes over the shared HUD while owner1's idle timer is pending.
        with mgr.call_scope('owner2', 'get_window_state', None, enable_os_hooks=False) as (tok2, _, _):
            time.sleep(0.14)  # Let owner1's idle timer expire while owner2 is in flight.
            assert hud.is_active_for(tok2)
            assert not any(cmd.get('visible') is False for cmd in host.commands)

        # Owner2 finishing must still be able to update status because HUD was not clobbered.
        deadline = time.monotonic() + 0.5
        while not any('等待下一步' in str(cmd.get('text', '')) for cmd in host.commands) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert any('等待下一步' in str(cmd.get('text', '')) for cmd in host.commands)

        # Once owner2's own idle timer expires, HUD hides cleanly.
        deadline = time.monotonic() + 0.5
        while not any(cmd.get('visible') is False for cmd in host.commands) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert host.commands[-1].get('visible') is False
    finally:
        mgr.close('owner1', keep_hud=False)
        mgr.close('owner2', keep_hud=False)
        hud.close()


def test_suspend_handoff_release_hides_only_if_unclaimed(tmp_path):
    class FakeHost:
        def __init__(self, mailbox):
            self.mailbox = mailbox
            self.commands = []

        def command(self, payload):
            self.commands.append(payload)
            return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

        def close(self):
            pass

    host = FakeHost(tmp_path)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    mgr = DirectDesktopSessionManager(
        idle_timeout_sec=5.0,
        hud_factory=lambda: hud,
        enabled=lambda: True,
    )
    try:
        # Case 1: Suspended with keep_hud=True, actor fails before claiming HUD -> release hides it.
        with mgr.call_scope('owner1', 'get_window_state', None, enable_os_hooks=False):
            pass
        _reason, _detail, release = mgr.suspend('owner1', keep_hud=True)
        assert not any(cmd.get('visible') is False for cmd in host.commands)
        release()
        assert host.commands[-1].get('visible') is False

        # Case 2: Suspended with keep_hud=True, actor claims HUD -> release is a safe no-op.
        host.commands.clear()
        with mgr.call_scope('owner2', 'get_window_state', None, enable_os_hooks=False):
            pass
        _reason, _detail, release2 = mgr.suspend('owner2', keep_hud=True)
        actor_token = HumanInterruptToken()
        assert hud.start(actor_token, label='执行中: test')
        release2()
        assert hud.is_active_for(actor_token)
        assert not any(cmd.get('visible') is False for cmd in host.commands)
        hud.hide(token=actor_token)
        assert host.commands[-1].get('visible') is False
    finally:
        mgr.close('owner1', keep_hud=False)
        mgr.close('owner2', keep_hud=False)
        hud.close()


def test_tool_task_scope_exit_closes_direct_desktop_session(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.computer_use import runtime
    from src.tool.tool_tasks import tool_task_scope

    class FakeHost:
        def __init__(self, mailbox):
            self.mailbox = mailbox
            self.commands = []

        def command(self, payload):
            self.commands.append(payload)
            return {'ok': True, 'hud_visible': bool(payload.get('visible'))}

        def close(self):
            pass

    host = FakeHost(tmp_path)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    mgr = DirectDesktopSessionManager(
        idle_timeout_sec=25.0,
        hud_factory=lambda: hud,
        enabled=lambda: True,
    )
    monkeypatch.setattr(runtime, '_direct_sessions', mgr)
    agent = SimpleNamespace()
    try:
        with tool_task_scope(agent):
            owner = runtime.owner_for_agent(agent)
            with mgr.call_scope(owner, 'get_window_state', None, enable_os_hooks=False):
                pass
            assert not any(cmd.get('visible') is False for cmd in host.commands)
        # Exiting tool_task_scope immediately hides the HUD without waiting for the 25s idle timeout.
        assert host.commands[-1].get('visible') is False
    finally:
        hud.close()
