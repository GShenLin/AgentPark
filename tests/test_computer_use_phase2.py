import json
import threading
import time

import pytest
from PIL import Image

from src.computer_use.human_guard import (
    HumanInputGuard, Win32LowLevelInputMonitor,
    HumanInterruptToken,
    HumanOverrideDetector,
    HumanOverrideInterrupt,
)
from src.computer_use.player_controls import POINTER_MOTION
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.service import ComputerUseService
from src.computer_use.windows_input import AGENTPARK_INPUT_SIGNATURE
from src.runtime_cancellation import CancellationRequested


def test_detector_ignores_agent_signed_input_and_triggers_on_double_escape():
    token = HumanInterruptToken()
    detector = HumanOverrideDetector(token, double_escape_window_sec=0.45)

    # Signed AgentPark Escape keys must never trigger human override.
    assert not detector.on_key_down(0x1B, AGENTPARK_INPUT_SIGNATURE, True, 1.0)
    assert not detector.on_key_down(0x1B, AGENTPARK_INPUT_SIGNATURE, True, 1.1)
    assert not token.is_triggered

    # Single human Escape does not trigger; slow second Escape outside window does not trigger.
    assert not detector.on_key_down(0x1B, 0, False, 2.0)
    assert not detector.on_key_down(0x1B, 0, False, 2.7)
    assert not token.is_triggered

    # Rapid double Escape triggers immediately.
    assert detector.on_key_down(0x1B, 0, False, 2.95)
    assert token.is_triggered
    assert token.reason == 'double_escape'


def test_shared_input_is_not_an_emergency_stop():
    token = HumanInterruptToken()
    detector = HumanOverrideDetector(token)
    seen = []
    monitor = Win32LowLevelInputMonitor(detector, player_edge=lambda *event: seen.append(event))
    for vk, point in [(POINTER_MOTION, (500, 500)), (POINTER_MOTION, (10, 10)), (1, (10, 10)), (87, None)]:
        monitor._player_input(vk, True, False, point)
        monitor._player_input(vk, True, True, point)
    assert len(seen) == 4 and not token.is_triggered
    detector.on_key_down(27, 0, False, 1.0)
    assert detector.on_key_down(27, 0, False, 1.2)
    monitor._player_input(1, False, False, (10, 10))
    assert token.reason == 'double_escape' and len(seen) == 4


def test_hud_stop_mailbox_triggers_interrupt_token_quickly(tmp_path):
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
        assert host.commands[-1]['action'] == 'hud'
        assert host.commands[-1]['visible'] is True

        started = time.monotonic()
        stop_tmp = tmp_path / 'stop.tmp'
        stop_tmp.write_text(json.dumps({'id': 'stop-1', 'reason': 'hud_stop_button'}), encoding='utf-8')
        stop_tmp.replace(tmp_path / 'stop.json')
        deadline = started + 0.5
        while not token.is_triggered and time.monotonic() < deadline:
            time.sleep(0.01)
        assert token.is_triggered
        assert token.reason == 'hud_stop_button'
        assert (time.monotonic() - started) < 0.25
    finally:
        hud.close()
        assert host.closed is True


def test_human_guard_cancels_in_flight_act_sequence():
    root = {'id': 1, 'app': 'process:C:\\demo.exe', 'pid': 1, 'process_started': 'now', 'title': 'Demo'}

    class SlowBackend:
        def __init__(self):
            self.executed = []
            self.token = None

        def resolve(self, w): return root.copy()
        def rectangle(self, w): return (0, 0, 400, 300)
        def observe(self, w, *args): return {'elements': [], 'focus': [1], 'native_focus': {'focus_id': 1}}
        def capture(self, w, *args): return Image.new('RGB', (400, 300), 'black')

        def act(self, action, w, obs, args, cancel):
            self.executed.append(action)
            # Simulate human hitting Escx2 right after step 0.
            self.token.trigger('double_escape', 'User double-pressed Escape')

    backend = SlowBackend()
    service = ComputerUseService(backend)
    state = service.call('get_window_state', 'a', {'window': root, 'settle_ms': 0})

    guard = HumanInputGuard(enable_os_hooks=False)
    with guard.session() as (token, cancel, _monitor):
        backend.token = token
        with pytest.raises(CancellationRequested):
            service.call('act_sequence', 'a', {
                'window': root,
                'observation_id': state['observation_id'],
                'steps': [
                    {'action': 'click', 'x': 20, 'y': 20},
                    {'action': 'type_text', 'text': 'should never run'},
                ],
            }, cancel)
        assert token.is_triggered
        assert token.reason == 'double_escape'
        assert backend.executed == ['click']
