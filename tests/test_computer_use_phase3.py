import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw

from src.computer_use.contracts import PointerFeedback, PointerPoint
from src.computer_use.fast_actor import (
    FastActorConfig,
    FastActorDecision,
    FastDesktopActor,
    SteeringQueue,
)
from src.computer_use import human_guard, runtime
from src.computer_use.human_guard import HumanInputGuard, HumanInterruptToken
from src.computer_use.service import ComputerUseService
from src.tool.tool_result_processing import process_tool_result_outcome


WIN = {'id': 77, 'app': 'process:C:\\demo.exe', 'pid': 77, 'process_started': 'now',
       'title': 'Demo Editor', 'is_foreground': True}


class MockDesktopBackend:
    def __init__(self, *, static_image=False):
        self.static_image = static_image
        self.step = 0
        self.actions = []

    def list_windows(self): return [WIN.copy()]
    def resolve(self, w): return WIN.copy()
    def rectangle(self, w): return (0, 0, 1600, 900)
    def observe(self, w, *args): return {'elements': [], 'focus': [1], 'native_focus': {'focus_id': 77}}

    def capture(self, w, cancel, mode):
        color = '#112233' if self.static_image else (
            f'#{min(255, 20 + self.step * 60):02x}3040'
        )
        img = Image.new('RGB', (1600, 900), color)
        draw = ImageDraw.Draw(img)
        draw.rectangle((400, 300, 620, 360), fill='#2e7d32')
        return img

    def act(self, action, w, obs, args, cancel):
        self.actions.append((action, dict(args)))
        self.step += 1
        if action in ('click', 'move', 'scroll'):
            return PointerFeedback((PointerPoint(action, args['x'], args['y']),))
        return None


class ScriptedVisionClient:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.calls = []

    def decide(self, *, prompt_text, images, cancel=None):
        self.calls.append((prompt_text, len(images)))
        item = self.decisions.pop(0)
        if callable(item):
            return item(prompt_text, images)
        return item


def test_fast_actor_completes_with_roi_zoom_and_batched_sequence():
    backend = MockDesktopBackend()
    service = ComputerUseService(backend)
    client = ScriptedVisionClient([
        FastActorDecision(
            kind='inspect_region',
            summary='Zoom into button area',
            roi={'x': 300, 'y': 220, 'width': 200, 'height': 120},
        ),
        FastActorDecision(
            kind='act_sequence',
            summary='Click box, type query, press Return',
            steps=[
                {'action': 'click', 'x': 450, 'y': 330, 'coordinate_space': 'window_pixels'},
                {'action': 'type_text', 'text': 'hello'},
                {'action': 'press_key', 'key': 'Return'},
            ],
        ),
        FastActorDecision(kind='done', summary='Search submitted and verified'),
    ])
    actor = FastDesktopActor(
        service, client,
        config=FastActorConfig(max_steps=6, settle_ms=0, enable_hud=False, enable_human_guard=False),
        human_guard=HumanInputGuard(enable_os_hooks=False),
    )

    result = actor.run(owner='test', goal='Search hello', window_hint='Demo')
    assert result.status == 'completed'
    assert result.steps_executed == 3
    assert result.llm_turns == 3
    # Turn 2 must receive both the main frame and the 1:1 ROI zoom crop.
    assert client.calls[1][1] == 2
    assert [a for a, _ in backend.actions] == ['click', 'type_text', 'press_key']
    assert backend.actions[0][1]['x'] == 450

    payload = result.to_tool_payload()
    processed = process_tool_result_outcome(json.dumps(payload, ensure_ascii=False))
    assert len(processed.images) == 1
    assert '<base64_image_data_truncated>' in processed.cleaned_result


def test_fast_actor_honors_live_steering_and_human_override():
    backend = MockDesktopBackend()
    service = ComputerUseService(backend)
    steering = SteeringQueue()
    token = HumanInterruptToken()
    seen_prompts = []

    def turn1(prompt, _imgs):
        seen_prompts.append(prompt)
        steering.push('Switch to dark mode instead')
        return FastActorDecision(
            kind='act_sequence',
            summary='Click menu',
            steps=[{'action': 'click', 'x': 100, 'y': 100}],
        )

    def turn2(prompt, _imgs):
        seen_prompts.append(prompt)
        token.trigger('double_escape', 'User pressed Escape twice')
        return FastActorDecision(kind='done', summary='unreachable')

    actor = FastDesktopActor(
        service, ScriptedVisionClient([turn1, turn2]),
        config=FastActorConfig(max_steps=5, settle_ms=0, enable_hud=False, enable_human_guard=False),
        human_guard=HumanInputGuard(enable_os_hooks=False),
    )
    result = actor.run(owner='test', goal='Open settings', interrupt_token=token, steering_queue=steering)
    assert 'Switch to dark mode instead' in seen_prompts[1]
    assert backend.actions == []
    assert [t.outcome for t in result.turn_timings] == ['invalidated', 'cancelled']
    assert result.status == 'interrupted_by_user'
    assert result.interrupt_reason == 'double_escape'


def test_live_steering_mid_batch_drops_remaining_inputs_and_reobserves():
    backend = MockDesktopBackend()
    service = ComputerUseService(backend)
    steering = SteeringQueue()
    seen = []

    class ChangeGoal:
        def on_sequence_step(self, payload):
            if payload['step_index'] == 1:
                steering.push('Do not type')

    service.add_listener(ChangeGoal())
    client = ScriptedVisionClient([
        FastActorDecision(kind='act_sequence', summary='click then type', steps=[
            {'action': 'click', 'x': 1, 'y': 2}, {'action': 'type_text', 'text': 'old goal'}]),
        FastActorDecision(kind='done', summary='verified'),
    ])
    cfg = FastActorConfig(settle_ms=0, enable_hud=False, enable_human_guard=False)
    result = FastDesktopActor(service, client, config=cfg).run(
        owner='test', goal='enter', steering_queue=steering, on_frame_event=seen.append)
    assert result.status == 'completed' and 'Do not type' in client.calls[1][0]
    assert [a for a, _ in backend.actions] == ['click']
    assert result.steps_executed == 1
    assert len(seen) == 2 and seen[0]['observation_id'] != seen[1]['observation_id']
    assert result.to_tool_payload()['turn_timings'][0]['outcome'] == 'invalidated'


def test_fast_actor_detects_visual_stall_and_confirmation_gate():
    backend = MockDesktopBackend(static_image=True)
    service = ComputerUseService(backend)
    repeat_click = [
        FastActorDecision(
            kind='act_sequence', summary='Retry click', steps=[{'action': 'click', 'x': 50, 'y': 50}],
        )
        for _ in range(4)
    ]
    actor = FastDesktopActor(
        service, ScriptedVisionClient(repeat_click),
        config=FastActorConfig(max_steps=6, stalled_limit=2, settle_ms=0, enable_hud=False, enable_human_guard=False),
        human_guard=HumanInputGuard(enable_os_hooks=False),
    )
    stalled = actor.run(owner='test', goal='Click unresponsive button')
    assert stalled.status == 'stalled'
    assert stalled.llm_turns == 2

    confirm_actor = FastDesktopActor(
        service,
        ScriptedVisionClient([
            FastActorDecision(
                kind='needs_confirmation',
                summary='About to send email',
                confirmation_reason='Sending external email requires explicit user approval.',
            )
        ]),
        config=FastActorConfig(max_steps=4, settle_ms=0, enable_hud=False, enable_human_guard=False),
        human_guard=HumanInputGuard(enable_os_hooks=False),
    )
    confirm = confirm_actor.run(owner='test', goal='Send email')
    assert confirm.status == 'needs_confirmation'
    assert 'external email' in (confirm.confirmation_reason or '')


def test_double_escape_during_hud_start_prevents_desktop_access(monkeypatch):
    backend = MockDesktopBackend()
    service = ComputerUseService(backend)
    monitor = Mock(start=Mock(return_value=True))
    install = Mock(return_value=monitor)
    monkeypatch.setattr(human_guard, 'Win32LowLevelInputMonitor', install)
    monkeypatch.setattr(service, 'call', Mock(wraps=service.call))
    hud = Mock()

    def start_hud(token, **kwargs):
        if monitor.start.called:
            detector = install.call_args.args[0]
            detector.on_key_down(0x1B, 0, False, 1.0)
            detector.on_key_down(0x1B, 0, False, 1.2)
        return True

    hud.start.side_effect = start_hud
    client = ScriptedVisionClient([FastActorDecision(kind='done', summary='ok')])
    actor = FastDesktopActor(service, client, hud=hud)
    result = actor.run(owner='test', goal='Verify stop')
    assert (result.status, result.interrupt_reason) == ('interrupted_by_user', 'double_escape')
    service.call.assert_not_called()
    assert not client.calls and not backend.actions
    monitor.stop.assert_called_once()
    hud.hide.assert_called_once()


def test_monitor_install_failure_blocks_actor_and_direct_input(monkeypatch):
    monitor = Mock(start=Mock(return_value=False))
    monkeypatch.setattr(human_guard, 'Win32LowLevelInputMonitor', lambda detector: monitor)
    service = ComputerUseService(MockDesktopBackend())
    monkeypatch.setattr(service, 'call', Mock(wraps=service.call))
    monkeypatch.setattr(runtime, '_service', service)
    hud = Mock()
    actor = FastDesktopActor(service, ScriptedVisionClient([]), hud=hud)
    result = actor.run(owner='test', goal='Fail closed')
    assert (result.status, result.interrupt_reason) == ('error', 'guard_failed')
    for method in ('click', 'activate_window', 'launch_app'):
        direct = json.loads(runtime.dispatch(method, {}, SimpleNamespace()))
        assert direct['status'] == 'error' and direct['interrupt_reason'] == 'guard_failed'
    hud.start.assert_not_called()
    service.call.assert_not_called()
    assert monitor.stop.call_count == 4


@pytest.mark.parametrize('failure', [False, RuntimeError('HUD not visible')])
def test_failed_stop_hud_is_closed_without_control(monkeypatch, failure):
    hud = Mock()
    hud.start.side_effect = [failure]
    monkeypatch.setattr('src.computer_use.fast_actor.loop.DesktopOverlayHud', lambda: hud)
    service = ComputerUseService(MockDesktopBackend())
    monkeypatch.setattr(service, 'call', Mock(wraps=service.call))
    actor = FastDesktopActor(service, ScriptedVisionClient([]), human_guard=HumanInputGuard(enable_os_hooks=False))
    result = actor.run(owner='test', goal='Check HUD')
    assert (result.status, result.interrupt_reason) == ('error', 'guard_failed')
    assert hud.start.call_args.kwargs['required'] is True
    hud.close.assert_called_once()
    service.call.assert_not_called()


def test_fast_actor_classifies_interrupts_before_hud_start():
    service = ComputerUseService(MockDesktopBackend())
    hud = Mock()

    for reason, expected_status in (
        ('hud_closed', 'error'),
        ('guard_failed', 'error'),
        ('skill_deactivated', 'stopped'),
        ('replaced_by_new_task', 'stopped'),
        ('double_escape', 'interrupted_by_user'),
    ):
        token = HumanInterruptToken()
        token.trigger(reason, f'triggered {reason}')
        out = FastDesktopActor(
            service,
            ScriptedVisionClient([]),
            hud=hud,
            human_guard=HumanInputGuard(enable_os_hooks=False),
        ).run(owner='test', goal='Check status', interrupt_token=token)
        assert out.status == expected_status
        assert out.interrupt_reason == reason
    hud.start.assert_not_called()
