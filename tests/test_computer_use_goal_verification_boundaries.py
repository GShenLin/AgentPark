"""Independent offline regression tests for goal verification close races, cleanup, and error boundaries."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch

from pydantic import BaseModel, field_validator
from pydantic_core import PydanticCustomError
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.goal_contracts import GoalAssessment, format_verification_error
from src.computer_use.fast_actor.learning.goal_error_format import MAX_VERIFICATION_ERROR_CHARS
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewExpired
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.fast_actor.vision_response import (
    VisualPreflightError,
    VisualRequestError,
    VisualResponseError,
)
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_goal_verification import (
    _JPEG_EPISODE_47,
    _JPEG_PREV,
    _StubVerifierClient,
    _make_actor,
    _make_campaign,
    _make_done_result,
    _make_episode,
    _make_sample,
    _post_release_obs,
)

_MARK = 'synthetic_boundary_marker_6744d63f'
_TOOL = 'verify_goal_completion'
_SATISFIED = dict(
    verdict='satisfied',
    visible_facts=['Completion marker visible on final frame.'],
    goal_alignment='Matches every goal requirement.',
    missing_or_contradicting='',
    cited_sources=['final_observation'],
)


def _tool_resp(payload: dict, name: str = _TOOL) -> CurlResponse:
    return CurlResponse(
        body=json.dumps({'choices': [{'message': {'tool_calls': [
            {'type': 'function', 'function': {'name': name, 'arguments': json.dumps(payload)}}
        ]}}]}),
        status_code=200,
    )


def _run_case(
    tmp_path: Path,
    responder,
    *,
    capture_stage: str = 'post_release_refresh',
    on_close_hook=None,
    on_guard_exit=None,
):
    sent: list[dict] = []
    progress: list[dict] = []
    closes: list[bool] = []
    stop_event = Event()
    episode = _make_episode([_make_sample(12, 1450, _JPEG_PREV), _make_sample(47, 2900, _JPEG_EPISODE_47)])
    final = _post_release_obs(
        timebase='session_ms', seq=54, at_ms=3400, shot_id='refresh-54', capture_stage=capture_stage,
    )
    result = _make_done_result(final_observation=final)
    actor = _make_actor(episode)

    if on_guard_exit is not None:
        @contextmanager
        def _guard_session(*_args, **_kwargs):
            try:
                yield
            finally:
                on_guard_exit(camp, stop_event)

        actor.human_guard = NS(session=_guard_session)

    def local_request(_transport, **kwargs):
        body = json.loads(kwargs['body'])
        sent.append(body)
        return responder(len(sent), body)

    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev)), \
            patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                  return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch.object(CurlHttpTransport, 'request', local_request):
        camp, _ = _make_campaign(tmp_path, rounds_budget=3, cancel_event=stop_event)
        client = OpenAIResponsesFastVisionClient(
            FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'},
        )
        orig_close = client.close

        def wrapped_close():
            closes.append(True)
            orig_close()
            if on_close_hook is not None:
                on_close_hook(camp, stop_event)

        client.close = wrapped_close
        camp.complete(actor, result, {}, lambda: client)
        row = camp.rounds[-1]
        receipt = apply_learning_outcome(dict(result.to_tool_payload(), learning=camp.payload()))
        brief = handoff(dict(receipt, assistance={}), tmp_path)
        detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    return sent, closes, progress, camp, row, receipt, detail, brief


@pytest.mark.parametrize('mode,expected_top,expected_gv,expected_stop', [
    ('cancel', 'stopped', 'verification_cancelled', 'cancelled'),
    ('human', 'interrupted_by_user', 'verification_cancelled', 'double_escape'),
    ('expire', 'unverified', 'verification_expired', 'goal_verification_expired'),
    ('steer', 'stopped', 'skipped', 'steered'),
])
def test_interruption_during_client_close_never_publishes_verified_or_success(
    tmp_path, mode, expected_top, expected_gv, expected_stop,
):
    def on_close(camp, stop_ev):
        if mode == 'cancel':
            stop_ev.set()
        elif mode == 'human':
            camp.run.token.trigger('double_escape', _MARK)
        elif mode == 'expire':
            camp.review_cancel.deadline = 0
        else:
            camp.run.steering.push('Change task.')

    sent, closes, progress, camp, row, receipt, detail, brief = _run_case(
        tmp_path, lambda _n, _b: _tool_resp(_SATISFIED), on_close_hook=on_close,
    )
    assert len(sent) == 1 and len(closes) == 1
    assert camp.stop == expected_stop
    assert receipt['status'] == detail['status'] == brief['status'] == expected_top
    assert receipt['goal_verification']['status'] == detail['goal_verification']['status'] == brief['goal_verification']['status'] == expected_gv
    assert receipt['goal_verification']['verified'] is False
    assert all(ev.get('state') != 'goal_verified' for ev in progress)
    assert progress[-1]['state'] == 'goal_unverified'
    for surface in (row, receipt, detail, brief, progress):
        assert _MARK not in json.dumps(surface)


def test_human_interrupt_during_guard_exit_after_close_never_publishes_verified(tmp_path):
    sent, closes, progress, camp, _row, receipt, detail, brief = _run_case(
        tmp_path,
        lambda _n, _b: _tool_resp(_SATISFIED),
        on_guard_exit=lambda c, _ev: c.run.token.trigger('double_escape', _MARK),
    )
    assert len(sent) == 1 and len(closes) == 1
    assert camp.stop == 'double_escape'
    assert receipt['status'] == detail['status'] == brief['status'] == 'interrupted_by_user'
    assert receipt['goal_verification']['status'] == 'verification_cancelled'
    assert all(ev.get('state') != 'goal_verified' for ev in progress)
    assert _MARK not in json.dumps(detail) and _MARK not in json.dumps(brief)


@pytest.mark.parametrize('mode,expected_top,expected_gv,expected_calls,expected_fragment', [
    ('valid', 'unverified', 'verification_failed', 1, 'verifier_close: RuntimeError'),
    ('stale', 'unverified', 'verification_failed', 4, 'final_observation'),
    ('cancel', 'stopped', 'verification_cancelled', 1, 'close failed (verifier_close: RuntimeError)'),
    ('expired', 'unverified', 'verification_expired', 1, 'close failed (verifier_close: RuntimeError)'),
])
def test_close_errors_preserve_primary_outcome_and_close_once(
    tmp_path, mode, expected_top, expected_gv, expected_calls, expected_fragment,
):
    def responder(_n, _b):
        if mode == 'stale':
            return _tool_resp(dict(_SATISFIED, cited_sources=['episode_frame:47']))
        if mode == 'cancel':
            raise CancellationRequested(_MARK)
        if mode == 'expired':
            raise StructuredReviewExpired(_MARK)
        return _tool_resp(_SATISFIED)

    sent, closes, progress, _camp, row, receipt, detail, brief = _run_case(
        tmp_path,
        responder,
        on_close_hook=lambda _c, _ev: (_ for _ in ()).throw(RuntimeError(_MARK)),
    )
    assert len(sent) == expected_calls and len(closes) == 1
    assert receipt['status'] == detail['status'] == brief['status'] == expected_top
    assert receipt['goal_verification']['status'] == detail['goal_verification']['status'] == brief['goal_verification']['status'] == expected_gv
    assert receipt['goal_verification']['verified'] is False
    assert progress[-1]['state'] == 'goal_unverified'
    err = receipt['goal_verification']['error'] or ''
    assert len(err) <= MAX_VERIFICATION_ERROR_CHARS
    assert expected_fragment in err
    if mode != 'valid':
        assert 'verifier_close: RuntimeError' in err
    if mode == 'stale':
        assert 'cited_sources' in err and 'final_observation' in err
    for surface in (row, receipt, detail, brief, progress):
        assert _MARK not in json.dumps(surface)


@pytest.mark.parametrize('study_mode,expected_top,expected_gv,expected_err', [
    ('close_only', 'unverified', 'verification_failed', 'study_close: RuntimeError'),
    ('cancel_and_close', 'stopped', 'verification_cancelled', 'close failed (study_close: RuntimeError)'),
    ('value_and_close', 'unverified', 'verification_failed', 'close failed (study_close: RuntimeError)'),
    ('cancel_on_close', 'stopped', 'verification_cancelled', 'cancelled'),
])
def test_study_client_close_lifecycle_preserves_primary_and_closes_once(
    tmp_path, monkeypatch, study_mode, expected_top, expected_gv, expected_err,
):
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    episode = _make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)])
    result = _make_done_result(final_observation=_post_release_obs())
    stop_ev = Event()
    camp, _ = _make_campaign(tmp_path, cancel_event=stop_ev)
    actor = _make_actor(episode)

    study_closes: list[bool] = []
    verifier_created: list[bool] = []

    def fake_study_read(_client, _bindings, _cancel):
        if study_mode == 'cancel_and_close':
            raise CancellationRequested(_MARK)
        if study_mode == 'value_and_close':
            raise ValueError(_MARK)
        return {'read': 1}

    actor.attempt.study = NS(pages={'p1': b'x'}, read=fake_study_read)

    def make_study_client():
        def close_study():
            study_closes.append(True)
            if study_mode == 'cancel_on_close':
                stop_ev.set()
                return
            raise RuntimeError(_MARK)

        return NS(close=close_study)

    verifier_spec = NS(
        factory=lambda: verifier_created.append(True) or _StubVerifierClient(lambda _: GoalAssessment(**_SATISFIED)),
        descriptor=None,
    )
    camp.complete(actor, result, {}, make_study_client, verifier_spec)
    assert len(study_closes) == 1 and not verifier_created
    receipt = apply_learning_outcome(dict(result.to_tool_payload(), learning=camp.payload()))
    brief = handoff(dict(receipt, assistance={}), tmp_path)
    detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert receipt['status'] == detail['status'] == brief['status'] == expected_top
    assert receipt['goal_verification']['status'] == expected_gv
    assert expected_err in (receipt['goal_verification']['error'] or '')
    assert _MARK not in json.dumps(detail) and _MARK not in json.dumps(brief)


def test_http_tool_custom_pydantic_unknown_stage_and_six_unknown_diagnostics(tmp_path):
    # 1) HTTP 503 with misleading message vs real HTTP 400 invalid_function_parameters code.
    def http_resp(kind):
        err = {'message': _MARK + (' invalid_function_parameters' if kind == 'misleading' else '')}
        if kind == 'schema':
            err['code'] = 'invalid_function_parameters'
        return CurlResponse(body=json.dumps({'error': err}), status_code=400 if kind == 'schema' else 503)

    for kind in ('plain', 'misleading', 'schema'):
        _, closes, _, _, _, receipt, detail, brief = _run_case(tmp_path, lambda _n, _b, k=kind: http_resp(k))
        assert len(closes) == 1
        err_text = receipt['goal_verification']['error'] or ''
        assert _MARK not in json.dumps(detail) and _MARK not in json.dumps(brief)
        if kind == 'schema':
            assert 'invalid_tool_schema' in err_text and '400' in err_text
        else:
            assert '503' in err_text and 'invalid_tool_schema' not in err_text

    # 2) Untyped exceptions cannot forge HTTP status or tool reason from raw message text.
    assert '418' not in format_verification_error(VisualRequestError(_MARK + ' (HTTP 418)'))
    assert 'incomplete' not in format_verification_error(VisualResponseError(_MARK + ' response.incomplete'))
    assert 'invalid_tool_schema' in format_verification_error(VisualRequestError(_MARK, reason_code='invalid_tool_schema'))
    preflight_err = format_verification_error(VisualPreflightError(_MARK))
    assert 'VisualPreflightError' in preflight_err and _MARK not in preflight_err

    # 3) Custom Pydantic error code is closed-set and never echoed.
    def raise_custom(_n, _b):
        class LocalModel(BaseModel):
            data: str

            @field_validator('data')
            @classmethod
            def _bad(cls, val):
                raise PydanticCustomError(val, 'custom')

        LocalModel.model_validate({'data': _MARK})

    _, _, _, _, _, rec_custom, detail_custom, brief_custom = _run_case(tmp_path, raise_custom)
    assert rec_custom['goal_verification']['status'] == 'verification_failed'
    assert _MARK not in json.dumps(detail_custom) and _MARK not in json.dumps(brief_custom)

    # 4) Unknown capture_stage does not reflect raw text; known stage stays informative.
    _, closes_u, _, _, _, rec_u, detail_u, brief_u = _run_case(
        tmp_path, lambda _n, _b: _tool_resp(_SATISFIED), capture_stage=_MARK,
    )
    assert not closes_u and rec_u['goal_verification']['status'] == 'missing_evidence'
    brief_u_diag = {k: v for k, v in brief_u.items() if k != 'screenshots'}
    assert _MARK not in json.dumps(detail_u) and _MARK not in json.dumps(brief_u_diag)
    assert _MARK not in json.dumps(rec_u['goal_verification']) and _MARK not in rec_u['summary']

    _, closes_k, _, _, _, rec_k, _, _ = _run_case(
        tmp_path, lambda _n, _b: _tool_resp(_SATISFIED), capture_stage='pre_control_observation',
    )
    assert not closes_k and rec_k['goal_verification']['status'] == 'missing_evidence'
    assert 'pre_control_observation' in rec_k['goal_verification']['missing_or_contradicting']

    # 5) Six unknown cited_sources with satisfied verdict preserves complete final_observation rule <= 220 chars.
    six_bad = dict(_SATISFIED, cited_sources=[f'{_MARK}_{i}' for i in range(6)])
    _, _, _, _, _, rec_six, detail_six, brief_six = _run_case(tmp_path, lambda _n, _b: _tool_resp(six_bad))
    six_err = rec_six['goal_verification']['error'] or ''
    assert len(six_err) <= MAX_VERIFICATION_ERROR_CHARS
    assert 'cited_sources[0,1,2,3,4,5]' in six_err
    assert 'satisfied verdict must cite final_observation' in six_err
    assert not six_err.endswith('...')
    assert _MARK not in json.dumps(detail_six) and _MARK not in json.dumps(brief_six)
