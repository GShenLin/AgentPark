import json
from PIL import Image, ImageDraw

from src.computer_use.contracts import PointerFeedback, PointerPoint
from src.computer_use.fast_actor import (
    FastActorConfig,
    FastActorDecision,
    FastDesktopActor,
    SteeringQueue,
)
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
    assert result.status == 'interrupted_by_user'
    assert result.interrupt_reason == 'double_escape'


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
