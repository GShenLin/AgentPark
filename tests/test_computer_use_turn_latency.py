"""Exercise the real chat payload, action service and actor without desktop or network I/O."""
import json
from types import SimpleNamespace

import pytest

from functions import computer_use_tools as tools
from src.computer_use import runtime
from src.computer_use.contracts import ComputerUseError, PointerAreaError
from src.computer_use.fast_actor import FastActorDecision
from src.computer_use.service import ComputerUseService
from src.providers.curl_types import CurlTransportError
from src.providers.openai_chat_runtime import OpenAIChatRuntime
from src.providers.provider_message_policy import MESSAGE_KIND_FIELD
from src.providers.tool_image_input import append_chat_tool_images
from src.tool.tool_result_processing import process_tool_result_outcome
from tests.test_computer_use_actor_plans import HOLD, game, run_actor, select
from tests.test_computer_use_timed_input import Scene, WINDOW, hold, observe


class Chat:
    def __init__(self):
        self.config = {'model': 'fixture'}
        self.messages = []

    def Message(self, role, content, persist=True, **kwargs):
        assert not persist
        self.messages.append(dict(role=role, content=content, **kwargs))


def frames(*values, historical=False, actor=False):
    shots = [dict(id=data, image_order=i, window=dict(id=i+1), mime_type='image/jpeg',
                  base64_image=data, historical=historical, seq=i, at_ms=i)
             for i, data in enumerate(values)]
    result = dict(kind='computer_use_state', screenshots=shots)
    if actor:
        result['actor_status'] = 'completed'
    return process_tool_result_outcome(result).images


def roi(data):
    crop = dict(base64_image=data, mime_type='image/png', origin_x=0, origin_y=0, width=16, height=16)
    return process_tool_result_outcome(dict(kind='computer_use_roi', window=WINDOW, roi=crop)).images


def payload(chat):
    return chat._build_chat_payload(messages=chat.messages, active_tools=[], reasoning_effort=None,
                                    thinking_mode=None, stream=False)['messages']


def images(chat):
    messages = payload(chat)
    assert MESSAGE_KIND_FIELD not in json.dumps(messages)
    return [m['content'][1]['image_url']['url'].split(',')[1] for m in messages
            if isinstance(m.get('content'), list)]


def test_chat_replaces_only_desktop_images_by_batch():
    chat = OpenAIChatRuntime(Chat())
    uploaded = dict(role='user', content=[dict(type='text', text='Screenshot 0'),
                                          dict(type='image_url', image_url=dict(url='data:image/png;base64,upload'))])
    chat.messages.append(uploaded)
    append_chat_tool_images(chat, [dict(base64='other', label='Screenshot 0')])
    # Below PRUNE_IMAGES_AT, older frames stay untouched in-place so Prompt KV Cache prefix stays 100% stable!
    append_chat_tool_images(chat, frames('old'))
    prefix_snapshot = list(chat.messages)
    append_chat_tool_images(chat, frames('primary', 'secondary') + frames('motion', historical=True))
    assert chat.messages[:len(prefix_snapshot)] == prefix_snapshot
    append_chat_tool_images(chat, roi('crop1'))
    append_chat_tool_images(chat, roi('crop2'))
    append_chat_tool_images(chat, frames('sample1', 'sample2', historical=True))
    assert images(chat) == ['upload', 'other', 'old', 'primary', 'secondary', 'motion', 'crop1', 'crop2', 'sample1', 'sample2']
    # Explicit low threshold triggers a single batch sweep keeping only uploaded/other + keep_recent desktop frames
    append_chat_tool_images(chat, frames('game', historical=True, actor=True), prune_at=4, keep_recent=2)
    assert images(chat) == ['upload', 'other', 'sample2', 'game']
    assert chat.messages[0] is uploaded


def test_long_chat_keeps_tool_pairs_and_one_current_batch():
    chat = OpenAIChatRuntime(Chat())
    for i in range(44):
        call = dict(id=str(i), type='function', function=dict(name='act_sequence', arguments='{}'))
        chat.messages.extend([dict(role='assistant', content=None, tool_calls=[call]),
                              dict(role='tool', tool_call_id=str(i), content='receipt')])
        append_chat_tool_images(chat, frames(f'frame{i}'))
        # Live desktop images stay strictly bounded <= PRUNE_IMAGES_AT while tool pairs stay intact
        assert 1 <= len(images(chat)) <= 16
        assert images(chat)[-1] == f'frame{i}'
        assert len(payload(chat)) >= 2*(i+1) + 1


def test_short_form_keeps_authority_and_uses_only_final_capture(monkeypatch):
    scene = Scene()
    service = ComputerUseService(scene)
    token = observe(service)['observation_id']
    args = dict(observation_id=token, steps=[hold(duration=80), dict(action='move_relative', dx=2, dy=0)])
    with pytest.raises(ComputerUseError, match='missing'):
        service.call('act_sequence', 'foreign', args)
    with pytest.raises(ComputerUseError, match='must match'):
        service.call('act_sequence', 'agent', dict(args, screenshotId='foreign'))
    with pytest.raises(ComputerUseError, match='boolean'):
        service.call('act_sequence', 'agent', dict(args, include_history='false'))
    assert not scene.device.log
    monkeypatch.setattr(tools, 'dispatch', lambda method, values, agent: service.call(method, 'agent', values))
    result = tools.act_sequence(**args)
    assert result['action_sampling']['reason'] == 'final_only'
    assert not scene.captured_held and len(result['screenshots']) == 1
    assert scene.device.log == [('w', True), (2, 0), ('w', False)]
    assert len(result['input_events']) == 3 and result['timing_ms']['playback'] >= 70
    with pytest.raises(ComputerUseError, match='consumed'):
        tools.act_sequence(**args)
    scene.device.log.clear()
    result = tools.act_sequence(WINDOW, result['observation_id'], [hold()], include_history=True)
    assert scene.captured_held and result['screenshots'][-1]['historical']


@pytest.mark.parametrize('reason', ['expired', 'process', 'bounds'])
def test_short_form_revalidates_target(monkeypatch, reason):
    scene = Scene()
    service = ComputerUseService(scene)
    token = observe(service)['observation_id']
    if reason == 'expired':
        service.observations[token].created -= 100
    if reason == 'process':
        monkeypatch.setattr(scene, 'resolve', lambda w: dict(w, process_started='changed'))
    if reason == 'bounds':
        monkeypatch.setattr(scene, 'rectangle', lambda w: (0, 0, 200, 200))
    with pytest.raises(ComputerUseError):
        service.call('act_sequence', 'agent', dict(observation_id=token, steps=[hold()]))
    assert not scene.device.log


def test_roi_reports_bounds_and_can_be_corrected_without_another_observation(monkeypatch):
    service = ComputerUseService(Scene())
    monkeypatch.setattr(runtime, '_service', service)
    agent = SimpleNamespace(_computer_use_owner='agent')
    args = dict(agent=agent, x=0, width=24, height=24, observation_id=observe(service)['observation_id'])
    error = json.loads(tools.inspect_region(y=920, **args))
    assert 'y=0..99' in error['error'] and not error['observation_consumed']
    assert json.loads(tools.inspect_region(y=60, **args))['status'] == 'success'


def test_transport_failure_returns_scoped_receipt_without_replaying(game):
    service, backend = game
    def decide(**kwargs):
        if backend.events:
            raise CurlTransportError('sensitive connection string', curl_exit_code=35)
        return FastActorDecision(kind='act_sequence', summary='walk', steps=[dict(HOLD, duration_ms=80)])

    result = run_actor(service, SimpleNamespace(decide_gameplay=decide), gameplay=select(service))
    data = result.to_tool_payload()
    assert result.status == 'error' and result.steps_executed == 1 and result.llm_turns == 2
    assert backend.events == [('w', True), ('w', False)]
    assert data['turn_timings'][-1]['outcome'] == 'transport_error'
    assert data['screenshots'][0]['historical'] and 'sensitive' not in json.dumps(data)


def test_pointer_guard_preserves_timing_without_reusing_stale_observation(game, monkeypatch):
    service, backend = game
    def reject(*args):
        raise PointerAreaError('outside authorized area')

    monkeypatch.setattr(service, 'run_actor_plan', reject)
    decision = FastActorDecision(kind='act_sequence', summary='walk', steps=[HOLD])
    client = SimpleNamespace(decide_gameplay=lambda **kwargs: decision)
    result = run_actor(service, client, gameplay=select(service))
    assert result.status == 'blocked' and result.turn_timings[0].outcome == 'blocked'
    assert not backend.events and result.final_observation is None
