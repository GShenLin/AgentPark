import json
import threading
import time

import pytest
from PIL import Image

from src.computer_use.human_guard import (
    HumanInputGuard,
    HumanInterruptToken,
    HumanOverrideDetector,
    HumanOverrideInterrupt,
)
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.service import ComputerUseService
from src.computer_use.windows_input import AGENTPARK_INPUT_SIGNATURE
from src.runtime_cancellation import CancellationRequested


def test_detector_ignores_agent_signed_input_and_triggers_on_double_escape():
    token = HumanInterruptToken()
    detector = HumanOverrideDetector(token, double_escape_window_sec=0.45, mouse_distance_threshold_px=24.0)

    # Signed AgentPark Escape keys and cursor moves must never trigger human override.
    assert not detector.on_key_down(0x1B, AGENTPARK_INPUT_SIGNATURE, True, 1.0)
    assert not detector.on_key_down(0x1B, AGENTPARK_INPUT_SIGNATURE, True, 1.1)
    assert not detector.on_mouse_move(100, 100, AGENTPARK_INPUT_SIGNATURE, True)
    assert not detector.on_mouse_move(600, 600, AGENTPARK_INPUT_SIGNATURE, True)
    assert not detector.on_mouse_button(AGENTPARK_INPUT_SIGNATURE, True)
    assert not token.is_triggered

    # Single human Escape does not trigger; slow second Escape outside window does not trigger.
    assert not detector.on_key_down(0x1B, 0, False, 2.0)
    assert not detector.on_key_down(0x1B, 0, False, 2.7)
    assert not token.is_triggered

    # Rapid double Escape triggers immediately.
    assert detector.on_key_down(0x1B, 0, False, 2.95)
    assert token.is_triggered
    assert token.reason == 'double_escape'


def test_detector_triggers_on_human_mouse_displacement_and_click():
    token = HumanInterruptToken()
    detector = HumanOverrideDetector(token, mouse_distance_threshold_px=24.0)

    # Agent moves cursor to (500, 500) -> sets anchor.
    assert not detector.on_mouse_move(500, 500, AGENTPARK_INPUT_SIGNATURE, True)
    # Minor human jitter (10px) does not trigger.
    assert not detector.on_mouse_move(508, 506, 0, False)
    assert not token.is_triggered
    # Deliberate human move (>= 24px from anchor) triggers immediately.
    assert detector.on_mouse_move(530, 500, 0, False)
    assert token.is_triggered
    assert token.reason == 'human_mouse_override'

    token2 = HumanInterruptToken()
    detector2 = HumanOverrideDetector(token2)
    assert detector2.on_mouse_button(0, False)
    assert token2.reason == 'human_mouse_override'


def test_hud_stop_mailbox_triggers_interrupt_token_quickly(tmp_path):
    class FakeHost:
        def __init__(self, mailbox):
            self.mailbox = mailbox
            self.commands = []
            self.closed = False

        def command(self, payload):
            self.commands.append(payload)
            return {'ok': True}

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
        (tmp_path / 'stop.json').write_text(json.dumps({'id': 'stop-1', 'reason': 'hud_stop_button'}), encoding='utf-8')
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
    with guard.session() as (token, cancel):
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
