import json
from threading import Event

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.review import TemporalReviewResult
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from src.runtime_cancellation import CancellationRequested


REVIEW_TOOL = 'submit_temporal_review'
IMAGES = [('At 0s', 'image/png', 'YQ=='), ('At 3s', 'image/jpeg', 'Yg==')]
VALID_RESULT = {'summary': 'Visible only in the second frame.', 'finding': True, 'frame_ids': [2]}


def _call(name=REVIEW_TOOL, arguments=None, *, status='completed'):
    return {
        'type': 'function_call',
        'name': name,
        'arguments': json.dumps(VALID_RESULT) if arguments is None else arguments,
        'status': status,
    }


def _completed(*output):
    return {'type': 'response.completed', 'response': {'status': 'completed', 'output': list(output)}}


def _sse(*events):
    return ''.join(f"event: {event['type']}\r\ndata: {json.dumps(event)}\r\n\r\n" for event in events)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: type('TestCredentials', (), {'base_url': 'https://example.invalid/v1/', 'headers': {}})(),
    )
    return OpenAIResponsesFastVisionClient(FastActorConfig(), provider_config={})


def _mock_response(monkeypatch, *events, status_code=200):
    requests = []

    def request(self, **kwargs):
        requests.append(kwargs)
        return CurlResponse(body=_sse(*events), status_code=status_code)

    monkeypatch.setattr(CurlHttpTransport, 'request', request)
    return requests


def test_review_requests_only_read_only_function_and_numbers_ordered_frames(client, monkeypatch):
    requests = _mock_response(
        monkeypatch,
        {'type': 'response.function_call_arguments.delta', 'delta': 'discard this partial payload'},
        {'type': 'response.function_call_arguments.done', 'arguments': json.dumps(VALID_RESULT)},
        _completed({'type': 'reasoning'}, _call()),
    )
    cancel = Event()

    result = client.review(prompt_text='When is the banner visible?', images=IMAGES, cancel=cancel)

    assert isinstance(result, TemporalReviewResult)
    assert result.model_dump() == VALID_RESULT
    request, = requests
    assert request['url'] == 'https://example.invalid/v1/responses'
    assert request['method'] == 'POST'
    assert request['headers']['Accept'] == 'text/event-stream'
    assert request['cancel_event'] is cancel
    payload = json.loads(request['body'])
    assert payload['model'] == FastActorConfig().model
    assert payload['reasoning'] == {'effort': FastActorConfig().reasoning_effort}
    assert payload['tool_choice'] == {'type': 'function', 'name': REVIEW_TOOL}
    assert payload['parallel_tool_calls'] is False
    tool, = payload['tools']
    assert tool['name'] == REVIEW_TOOL
    assert tool['strict'] is True
    assert set(tool['parameters']['required']) == {'summary', 'finding', 'frame_ids'}
    assert tool['parameters']['additionalProperties'] is False
    assert 'untrusted evidence' in payload['instructions']
    assert 'do not guess what happened between frames' in payload['instructions']
    assert payload['input'] == [{'type': 'message', 'role': 'user', 'content': [
        {'type': 'input_text', 'text': 'When is the banner visible?'},
        {'type': 'input_text', 'text': 'Frame ID 1: At 0s'},
        {'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='},
        {'type': 'input_text', 'text': 'Frame ID 2: At 3s'},
        {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,Yg=='},
    ]}]


def test_decide_still_uses_the_desktop_step_function(client, monkeypatch):
    requests = _mock_response(monkeypatch, _completed(_call('desktop_step', '{"kind":"done","summary":"Done"}')))

    decision = client.decide(prompt_text='Finish the task.', images=IMAGES)

    assert decision.kind == 'done'
    payload = json.loads(requests[0]['body'])
    assert [tool['name'] for tool in payload['tools']] == ['desktop_step']
    assert payload['tools'][0]['strict'] is False  # Optional fields are mutually exclusive across actions.
    assert payload['tool_choice']['name'] == 'desktop_step'
    assert payload['input'][0]['content'][1]['text'] == 'At 0s'


@pytest.mark.parametrize(('events', 'message'), [
    ([], 'without response.completed'),
    ([{'type': 'response.function_call_arguments.done', 'arguments': '{}'}], 'without response.completed'),
    ([_completed()], 'exactly one'),
    ([_completed(_call('desktop_step'))], 'exactly one'),
    ([_completed(_call(), _call())], 'exactly one'),
    ([_completed(_call(), _call('desktop_step'))], 'exactly one'),
    ([_completed(_call()), _completed(_call())], 'single response.completed'),
    ([_completed(_call(status='in_progress'))], 'completed submit_temporal_review'),
    ([_completed(_call(arguments=VALID_RESULT))], 'as a JSON string'),
    ([_completed(_call(arguments=' '))], 'non-empty'),
    ([{'type': 'response.incomplete'}], 'response.incomplete'),
    ([{'type': 'error'}, _completed(_call())], 'did not complete'),
])
def test_review_rejects_invalid_function_stream(client, monkeypatch, events, message):
    _mock_response(monkeypatch, *events)

    with pytest.raises(RuntimeError, match=message):
        client.review(prompt_text='Review.', images=IMAGES)


@pytest.mark.parametrize('arguments', [
    'not JSON',
    '{}',
    json.dumps(VALID_RESULT | {'summary': '   '}),
    json.dumps(VALID_RESULT | {'finding': 'true'}),
    json.dumps(VALID_RESULT | {'frame_ids': ['2']}),
    json.dumps(VALID_RESULT | {'frame_ids': [True]}),
    json.dumps(VALID_RESULT | {'frame_ids': [0]}),
    json.dumps(VALID_RESULT | {'frame_ids': [2, 2]}),
    json.dumps(VALID_RESULT | {'frame_ids': []}),
    json.dumps(VALID_RESULT | {'steps': []}),
])
def test_review_rejects_invalid_result_contract(client, monkeypatch, arguments):
    _mock_response(monkeypatch, _completed(_call(arguments=arguments)))

    with pytest.raises(ValidationError):
        client.review(prompt_text='Review.', images=IMAGES)


def test_review_rejects_evidence_outside_supplied_frames(client, monkeypatch):
    _mock_response(monkeypatch, _completed(_call(arguments=json.dumps(VALID_RESULT | {'frame_ids': [3]}))))

    with pytest.raises(ValueError, match='frame that was not supplied'):
        client.review(prompt_text='Review.', images=IMAGES)


def test_review_accepts_inconclusive_result_without_evidence(client, monkeypatch):
    data = {'summary': 'Cannot determine from the samples.', 'finding': False, 'frame_ids': []}
    _mock_response(monkeypatch, _completed(_call(arguments=json.dumps(data))))

    assert client.review(prompt_text='Review.', images=IMAGES).model_dump() == data


def test_review_does_not_request_without_screenshots_or_if_cancelled(client, monkeypatch):
    requests = _mock_response(monkeypatch)
    cancel = Event()
    cancel.set()

    with pytest.raises(ValueError, match='at least one screenshot'):
        client.review(prompt_text='Review.', images=[])
    with pytest.raises(CancellationRequested):
        client.review(prompt_text='Review.', images=IMAGES, cancel=cancel)
    assert requests == []


def test_review_does_not_return_results_after_cancellation(client, monkeypatch):
    cancel = Event()

    def request(self, *, cancel_event, **_):
        assert cancel_event is cancel
        cancel.set()
        return CurlResponse(body=_sse(_completed(_call())), status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', request)

    with pytest.raises(CancellationRequested):
        client.review(prompt_text='Review.', images=IMAGES, cancel=cancel)


def test_review_surfaces_http_failure(client, monkeypatch):
    _mock_response(monkeypatch, status_code=503)

    with pytest.raises(RuntimeError, match='HTTP 503'):
        client.review(prompt_text='Review.', images=IMAGES)


@pytest.mark.parametrize('echo', [
    'super-secret-token',
    'Bearer super-secret-token',
    'x' * 217 + 'super-secret-token',
    'x' * 210 + 'Bearer super-secret-token',
])
def test_review_surfaces_redacted_structured_http_error_message(monkeypatch, echo):
    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: type('TestCredentials', (), {
            'base_url': 'https://example.invalid/v1/',
            'headers': {'Authorization': 'Bearer super-secret-token'},
        })(),
    )
    client = OpenAIResponsesFastVisionClient(FastActorConfig(), provider_config={})
    monkeypatch.setattr(
        CurlHttpTransport,
        'request',
        lambda self, **kwargs: CurlResponse(
            body=json.dumps({'error': {'message': 'Bad schema for ' + echo, 'debug': 'untrusted'}}),
            status_code=400,
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        client.review(prompt_text='Review.', images=IMAGES)
    assert 'HTTP 400' in str(exc_info.value)
    assert 'Bad schema' in str(exc_info.value)
    detail = str(exc_info.value).split('HTTP 400): ')[1]
    assert len(detail) <= 240 and 'untrusted' not in detail
    assert 'super' not in detail
    assert '[redacted]' in detail or len(detail) == 240
