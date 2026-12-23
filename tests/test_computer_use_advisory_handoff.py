"""End-to-end handoff and recovery tests for ParallelAdvisor visual failure diagnostics."""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.advice_contracts import Advice
from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.advisory_diagnostics import MAX_ADVISORY_ERROR_CHARS
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.fast_actor.vision_response import VisualRequestError, VisualStreamError
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlResponse
from tests import test_computer_use_goal_verification as fx

_SECRET = 'secret_advisor_marker_9f21a'
_CREDS = 'Bearer sk-live-secret-token-999'
_PATH = r'C:\Users\secret\vault\token.json'


def _find_marker_paths(obj, marker: str, prefix: str = '') -> list[str]:
    paths: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if marker in str(k):
                paths.append(f'{prefix}.<key>')
            paths.extend(_find_marker_paths(v, marker, f'{prefix}.{k}'))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            paths.extend(_find_marker_paths(v, marker, f'{prefix}[{i}]'))
    elif isinstance(obj, str) and marker in obj:
        paths.append(prefix)
    return paths


def _make_chat_client() -> OpenAIResponsesFastVisionClient:
    return OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=False),
        provider_config={'type': 'deepseek'},
    )


def _tool_response(tool_name: str, payload: dict) -> CurlResponse:
    fn = {'name': tool_name, 'arguments': json.dumps(payload)}
    body = {'choices': [{'message': {'tool_calls': [{'type': 'function', 'function': fn}]}}]}
    return CurlResponse(body=json.dumps(body), status_code=200)


def _run_handoff_scenario(tmp_path: Path, case: str):
    sent: list[dict] = []
    workers: list[Thread] = []
    actor = fx._make_actor(fx._make_episode([
        fx._make_sample(12, 1450, fx._JPEG_PREV),
        fx._make_sample(47, 2900, fx._JPEG_EPISODE_47),
    ]))
    final = fx._post_release_obs(timebase='session_ms', seq=54, at_ms=3400, shot_id='refresh-54')
    result = fx._make_done_result(summary='actor done claim', final_observation=final)

    def local_request(_transport, **kwargs):
        body = json.loads(kwargs['body'])
        sent.append(body)
        tool = body['tools'][0]['function']['name']
        assert tool == 'submit_advice'
        if case == 'ok':
            return _tool_response(tool, {'note': 'Check the left corridor.'})
        if case == 'wrong_tool':
            return _tool_response(_SECRET, {'note': 'ignored'})
        if case == 'http_503':
            err = {'message': f'{_SECRET} {_CREDS} {_PATH} invalid_function_parameters'}
            return CurlResponse(body=json.dumps({'error': err}), status_code=503)
        if case == 'http_400_schema':
            err = {'code': 'invalid_function_parameters', 'message': f'{_SECRET} bad schema'}
            return CurlResponse(body=json.dumps({'error': err}), status_code=400)
        if case == 'schema_extra':
            return _tool_response(tool, {'note': 'ok', _SECRET: 'extra'})
        if case == 'stream':
            raise VisualStreamError(f'{_SECRET} {_CREDS}')
        if case == 'dynamic':
            raise type(_SECRET, (Exception,), {})(f'{_SECRET} {_PATH}')
        raise AssertionError(case)

    def capture_thread(*args, **kwargs):
        worker = Thread(*args, **kwargs)
        workers.append(worker)
        return worker

    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress'), \
            patch(
                'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                return_value=SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': _CREDS}),
            ), \
            patch.object(CurlHttpTransport, 'request', local_request):
        camp, _ = fx._make_campaign(tmp_path, goal='Reach the courtyard.')
        advisor = ParallelAdvisor(_make_chat_client(), share_image=True)
        with patch('src.computer_use.fast_actor.advisory.Thread', side_effect=capture_thread):
            advisor.consult(
                scope=(1,), goal='Reach the courtyard.', steering=[], trace=[], live=True,
                images=[('frame 54', 'image/jpeg', fx._B64_FINAL_54)], cancel=Event(),
            )
            assert len(workers) == 1
            workers[0].join(timeout=15)
            assert not workers[0].is_alive()
            delivered_note = ''
            if case == 'ok':
                delivered_note = advisor.consult(
                    scope=(1,), goal='Reach the courtyard.', steering=[], trace=[], live=True,
                    images=[('frame 55', 'image/jpeg', fx._B64_FINAL_54)], cancel=Event(),
                )
        metadata = advisor.close()

        if case == 'ok':
            return dict(sent=sent, metadata=metadata, delivered_note=delivered_note)

        camp.complete(actor, result, metadata, lambda: _make_chat_client())
        row = camp.rounds[-1]
        payload = apply_learning_outcome(dict(result.to_tool_payload(), assistance=metadata, learning=camp.payload()))
        brief = handoff(payload, tmp_path)
        detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
        return dict(sent=sent, camp=camp, row=row, payload=payload, detail=detail, brief=brief)


def test_advisor_ok_completes_and_delivers_advice(tmp_path):
    out = _run_handoff_scenario(tmp_path, 'ok')
    assert len(out['sent']) == 1
    assert out['metadata']['requests'] == 1
    assert out['metadata']['completed'] == 1
    assert out['metadata']['delivered'] == 1
    assert out['metadata']['error'] is None
    assert 'Check the left corridor.' in out['delivered_note']


@pytest.mark.parametrize(
    ('case', 'expected_calls', 'expected_error', 'expect_interruption'),
    [
        ('wrong_tool', 4, 'VisualResponseError: unexpected or missing tool call', False),
        ('http_503', 1, 'VisualRequestError: provider request failed (HTTP 503)', False),
        ('http_400_schema', 1, 'VisualRequestError: provider rejected tool schema (invalid_tool_schema, HTTP 400)', False),
        ('schema_extra', 4, 'ValidationError: Advice validation failed: extra top-level field not permitted', False),
        ('stream', 1, 'VisualStreamError: stream interrupted before completed response', True),
        ('dynamic', 1, 'UnknownError', False),
    ],
)
def test_advisor_failures_sanitize_both_handoff_outputs_and_preserve_skipped_goal_semantics(
    tmp_path, case, expected_calls, expected_error, expect_interruption,
):
    out = _run_handoff_scenario(tmp_path, case)
    assert len(out['sent']) == expected_calls
    assert out['camp'].stop == 'advisor_error'
    assert out['brief']['status'] == 'unverified'
    assert out['detail']['status'] == 'unverified'
    assert out['brief']['goal_verification']['status'] == 'skipped'
    assert out['detail']['goal_verification']['status'] == 'skipped'

    assert out['detail']['assistance']['error'] == expected_error
    assert out['brief']['assistance']['error'] == expected_error
    assert out['detail']['learning']['rounds'][0]['advisory']['error'] == expected_error
    assert out['brief']['learning']['rounds'][0]['advisory']['error'] == expected_error
    assert len(expected_error) <= MAX_ADVISORY_ERROR_CHARS

    interruptions = out['detail']['assistance']['transport_interruptions']
    if expect_interruption:
        assert interruptions == [{'source': 1, 'error': expected_error, 'recovered_at': None}]
    else:
        assert interruptions == []

    for surface in (out['row'], out['payload'], out['detail'], out['brief']):
        for secret in (_SECRET, _CREDS, _PATH):
            assert _find_marker_paths(surface, secret) == []


@pytest.mark.parametrize(
    ('exc_factory', 'expected_label'),
    [
        (
            lambda: VisualStreamError(f'{_SECRET} dropped'),
            'VisualStreamError: stream interrupted before completed response',
        ),
        (
            lambda: CurlNetworkError(f'{_SECRET} reset', unsent=False, curl_exit_code=56),
            'CurlNetworkError curl=56',
        ),
    ],
)
@pytest.mark.parametrize('failure_count', [1, 2])
def test_recoverable_advisor_interruption_waits_for_new_frame_recovers_or_halts(
    exc_factory, expected_label, failure_count,
):
    seen_images: list[str] = []
    closed = Event()

    class StubClient:
        def advise(self, *, prompt_text, images, cancel):
            seen_images.append(images[0][2])
            if len(seen_images) <= failure_count:
                raise exc_factory()
            return Advice(note='recovered after new frame')

        def close(self):
            closed.set()

    advisor = ParallelAdvisor(StubClient(), share_image=True)
    workers: list[Thread] = []

    def capture_thread(*args, **kwargs):
        w = Thread(*args, **kwargs)
        workers.append(w)
        return w

    delivered = ''
    with patch('src.computer_use.fast_actor.advisory.Thread', side_effect=capture_thread):
        for frame_img in ('frame_1', 'frame_2', 'frame_3'):
            delivered = advisor.consult(
                scope=(1,), goal='track', steering=[], trace=[], live=True,
                images=[('frame', 'image/jpeg', frame_img)], cancel=Event(),
            )
            if workers:
                workers[-1].join(timeout=5)
                assert not workers[-1].is_alive()

    stats = advisor.close()
    assert closed.is_set()
    assert seen_images == ['frame_1', 'frame_2']
    assert stats['requests'] == 2
    assert _find_marker_paths(stats, _SECRET) == []
    if failure_count == 1:
        assert stats['error'] is None
        assert stats['completed'] == 1
        assert stats['delivered'] == 1
        assert 'recovered after new frame' in delivered
        assert stats['transport_interruptions'] == [
            {'source': 1, 'error': expected_label, 'recovered_at': 2},
        ]
    else:
        assert stats['error'] == expected_label
        assert stats['completed'] == 0
        assert stats['delivered'] == 0
        assert delivered == ''
        assert stats['transport_interruptions'] == [
            {'source': 1, 'error': expected_label, 'recovered_at': None},
        ]


def test_non_recoverable_fault_stops_retries_and_preserves_counts():
    calls = 0
    closed = Event()

    class FailingClient:
        def advise(self, **kwargs):
            nonlocal calls
            calls += 1
            raise VisualRequestError(f'{_SECRET} gateway error', reason_code='provider_http_error', http_status=503)

        def close(self):
            closed.set()

    advisor = ParallelAdvisor(FailingClient(), share_image=True)
    workers: list[Thread] = []

    def capture_thread(*args, **kwargs):
        w = Thread(*args, **kwargs)
        workers.append(w)
        return w

    with patch('src.computer_use.fast_actor.advisory.Thread', side_effect=capture_thread):
        for idx in range(4):
            assert advisor.consult(
                scope=(1,), goal='track', steering=[], trace=[], live=True,
                images=[('frame', 'image/jpeg', f'img_{idx}')], cancel=Event(),
            ) == ''
            if workers:
                workers[-1].join(timeout=5)
                assert not workers[-1].is_alive()

    stats = advisor.close()
    assert closed.is_set()
    assert calls == 1
    assert stats['requests'] == 1
    assert stats['completed'] == 0
    assert stats['error'] == 'VisualRequestError: provider request failed (HTTP 503)'
    assert _find_marker_paths(stats, _SECRET) == []


def test_in_flight_cancellation_and_close_preserve_cancelled_count_and_cleanup():
    started = Event()
    release = Event()
    closed = Event()
    cancel_seen = Event()

    class BlockingClient:
        def advise(self, *, prompt_text, images, cancel):
            started.set()
            assert release.wait(5)
            if cancel.is_set():
                cancel_seen.set()
            raise VisualStreamError(f'{_SECRET} late stream error after close')

        def close(self):
            closed.set()

    advisor = ParallelAdvisor(BlockingClient(), share_image=True)
    advisor.consult(
        scope=(1,), goal='track', steering=[], trace=[], live=True,
        images=[('frame', 'image/jpeg', 'img_1')], cancel=Event(),
    )
    assert started.wait(5)
    stats = advisor.close()
    assert stats['cancelled'] == 1
    assert stats['error'] is None
    release.set()
    assert closed.wait(5)
    assert cancel_seen.is_set()
    assert advisor.consult(
        scope=(1,), goal='track', steering=[], trace=[], live=True,
        images=[('frame', 'image/jpeg', 'img_2')], cancel=Event(),
    ) == ''


@pytest.mark.parametrize('kind', ['plain', 'fake_len', 'broken_len'])
def test_advisor_worker_thread_validation_error_with_str_length_subclasses_in_both_handoffs(tmp_path, kind):
    len_calls: list[str] = []
    escaped: list[str] = []

    class FakeLength(str):
        def __len__(self):
            len_calls.append('fake')
            return 818181

    class BrokenLength(str):
        def __len__(self):
            len_calls.append('broken')
            raise RuntimeError(f'broken {_SECRET}')

    cls = {'plain': str, 'fake_len': FakeLength, 'broken_len': BrokenLength}[kind]
    with pytest.raises(ValidationError) as val_exc:
        Advice.model_validate({'note': cls('x' * 321)})
    assert val_exc.value.errors()[0]['type'] == 'string_too_long'

    def record_escape(info):
        escaped.append(f'{info.exc_type.__name__}: {info.exc_value}')

    with patch('threading.excepthook', record_escape), \
            patch.object(OpenAIResponsesFastVisionClient, 'advise', side_effect=val_exc.value) as mocked_advise:
        out = _run_handoff_scenario(tmp_path, 'injected_validation_error')

    assert mocked_advise.call_count == 1
    assert not out['sent']
    assert escaped == []
    assert len_calls == []
    assert out['camp'].stop == 'advisor_error'
    assert out['brief']['status'] == 'unverified'
    assert out['detail']['status'] == 'unverified'
    assert out['brief']['goal_verification']['status'] == 'skipped'
    assert out['detail']['goal_verification']['status'] == 'skipped'

    expected = (
        'ValidationError: Advice validation failed: note: string too long (321/320)'
        if kind == 'plain'
        else 'ValidationError: Advice validation failed: note: string too long'
    )
    assert out['row']['advisory']['error'] == expected
    assert out['detail']['assistance']['error'] == expected
    assert out['brief']['assistance']['error'] == expected
    assert out['detail']['learning']['rounds'][0]['advisory']['error'] == expected
    assert out['brief']['learning']['rounds'][0]['advisory']['error'] == expected

    for surface in (out['row'], out['payload'], out['detail'], out['brief']):
        assert _find_marker_paths(surface, _SECRET) == []
        assert _find_marker_paths(surface, '818181') == []
