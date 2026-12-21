"""Only a new observation can restore a failed visual stream."""
from threading import Event
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor.advice_contracts import Advice
from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.vision_response import (
    VisualResponseError,
    VisualStreamError,
    can_review_new_frame,
    extract_function_arguments,
    parse_stream_event,
    transport_label,
)
from src.computer_use.realtime.drive import Drive
from src.providers.openai_transport_errors import OpenAIResponseIncompleteError, OpenAITransportError
from tests.test_computer_use_actor_plans import game, run_actor
from tests.test_computer_use_advisory import Strategy, finish_request
from tests.test_computer_use_live import live, wait_for


def test_incomplete_model_output_is_not_a_transport_retry():
    assert not can_review_new_frame(OpenAIResponseIncompleteError(response={}, reason='max_output_tokens'))


@pytest.mark.parametrize('failure_count', [1, 2])
def test_interrupted_advisor_does_not_send_the_same_image_twice(failure_count):
    client = Strategy()
    images = []

    def advice(**kw):
        images.append(kw['images'][0][2])
        if len(images) <= failure_count:
            raise OpenAITransportError('private connection details')
        return Advice(note='restored')

    client.advise = advice
    advisor = ParallelAdvisor(client, share_image=True)
    for image in ('one', 'two', 'three'):
        msg = advisor.consult(scope=(1,), goal='verify', live=True, steering=[], trace=[],
                              images=[('frame', 'image/jpeg', image)], cancel=Event())
        finish_request(advisor)
    stats = advisor.close()
    assert images == ['one', 'two']
    assert 'private' not in str(stats)
    assert stats['error'] == (None if failure_count == 1 else 'OpenAITransportError')
    assert ('restored' in msg) == (failure_count == 1)
    assert stats['transport_interruptions'] == [
        dict(source=1, error='OpenAITransportError', recovered_at=2 if failure_count == 1 else None)]


def test_actor_drops_held_input_before_replacing_broken_stream(game):
    service, device = game
    device.relative = lambda dx, dy: None
    frames = []

    def decide(**kw):
        frames.append(kw['prompt_text'])
        if len(frames) == 1:
            return Decision(kind='drive', summary='begin', drive=Drive(view='search', keys=['w']))
        if len(frames) == 2:
            wait_for(lambda: ('w', True) in device.events)
            raise OpenAITransportError('private connection details')
        assert device.events[-1] == ('w', False)
        assert 'OpenAITransportError' in frames[-1]
        return Decision(kind='done', summary='new observation')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'completed' and len(frames) == 3
    assert device.events == [('w', True), ('w', False)]
    assert 'private' not in str(result.to_tool_payload())


def test_visual_stream_and_response_errors_preserve_diagnostic_and_recover_once(game):
    with pytest.raises(VisualStreamError, match='without response.completed') as stream_exc:
        extract_function_arguments(None, 'live_game')
    assert can_review_new_frame(stream_exc.value)
    assert 'without response.completed' in transport_label(stream_exc.value)

    with pytest.raises(VisualResponseError, match='response.incomplete') as inc_exc:
        parse_stream_event({'type': 'response.incomplete'}, 'live_game')
    assert not can_review_new_frame(inc_exc.value)
    assert 'response.incomplete' in transport_label(inc_exc.value)

    service, device = game
    device.relative = lambda dx, dy: None
    prompts = []

    def decide(**kw):
        prompts.append(kw['prompt_text'])
        if len(prompts) == 1:
            return Decision(kind='drive', summary='begin', drive=Drive(view='search', keys=['w']))
        if len(prompts) == 2:
            wait_for(lambda: ('w', True) in device.events)
            raise VisualResponseError('Expected exactly one live_game function call in the completed response.')
        assert 'Expected exactly one live_game function call' in prompts[-1]
        if len(prompts) == 3:
            raise VisualStreamError('Responses stream ended without response.completed.')
        assert device.events[-1] == ('w', False)
        assert 'without response.completed' in prompts[-1]
        return Decision(kind='done', summary='recovered')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'completed' and len(prompts) == 4


def test_repeated_visual_response_error_surfaces_sanitized_cause(game):
    service, _ = game

    def decide(**kw):
        raise VisualResponseError('Expected exactly one live_game function call in the completed response.')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'error'
    assert 'Expected exactly one live_game function call' in result.summary
    assert '(RuntimeError)' not in result.summary

