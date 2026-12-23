"""Independent regression tests for goal verification grounding errors and failure receipts.

All tests run strictly offline using synthetic JPEGs, temporary directories, real Chat Completions
wire encoding, and Campaign.complete -> apply_learning_outcome -> handoff (both detail_file and brief).
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from pydantic import BaseModel, ConfigDict, ValidationError
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.goal_contracts import (
    EvidenceSource,
    EvidenceValidationError,
    GoalAssessment,
    GoalVerificationRecord,
    format_verification_error,
)
from src.computer_use.fast_actor.learning.goal_error_format import MAX_VERIFICATION_ERROR_CHARS
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewExpired
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.fast_actor.vision_response import (
    VisualRequestError,
    VisualResponseError,
    VisualStreamError,
)
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlHttpError, CurlNetworkError, CurlResponse, CurlTransportError, CurlTransportTimeout
from src.providers.openai_transport_errors import OpenAITransportError
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_goal_verification import (
    _JPEG_EPISODE_47,
    _StubVerifierClient,
    _make_actor,
    _make_campaign,
    _make_done_result,
    _make_episode,
    _make_sample,
    _post_release_obs,
    _session_final_obs,
)

_MARK = 'SYNTHETIC_LEAK_MARKER_456A7854'
_SECRET = 'Bearer sk-syntheticSecretToken1234567890abcd'
_PATH = r'C:\Users\secret_user\.env\credentials.json'
_IMG = 'data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/'
_BEGIN = 'BEGIN_UNTRUSTED_PREVIOUS_DRAFT_JSON'
_TOOL = 'verify_goal_completion'


def _run_chat_completions_flow(tmp_path: Path, responder, *, actor_claim: str = 'Actor claims done'):
    sent: list[dict] = []

    def local_request(_transport, **kwargs):
        sent.append(json.loads(kwargs['body']))
        return responder(len(sent), sent[-1])

    episode = _make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)])
    final = _post_release_obs(timebase='session_ms', seq=54, at_ms=3400, shot_id='refresh-54')
    result = _make_done_result(summary=actor_claim, final_observation=final)
    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress'), \
            patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                  return_value=NS(base_url='https://example.invalid/v1', headers={'Authorization': _SECRET})), \
            patch.object(CurlHttpTransport, 'request', local_request):
        client = OpenAIResponsesFastVisionClient(
            FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'},
        )
        camp, _ = _make_campaign(tmp_path, rounds_budget=3)
        camp.complete(_make_actor(episode), result, {}, lambda: client)
        row = camp.rounds[-1]
        receipt = apply_learning_outcome(dict(result.to_tool_payload(), learning=camp.payload()))
        brief = handoff(dict(receipt, assistance={}), tmp_path)
        detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    return sent, camp, row, receipt, detail, brief


def _tool_resp(name: str, payload: dict) -> CurlResponse:
    body = {'choices': [{'message': {'tool_calls': [{'type': 'function', 'function': {
        'name': name, 'arguments': json.dumps(payload),
    }}]}}]}
    return CurlResponse(body=json.dumps(body), status_code=200)


def test_goal_assessment_check_omits_raw_cited_values_and_preserves_actionable_semantics():
    allowed = {'episode_frame:47', 'final_observation'}
    long_bad = GoalAssessment(
        verdict='not_met', visible_facts=['Still in corridor'], goal_alignment='Target not shown',
        missing_or_contradicting='Target absent.', cited_sources=['episode_frame:47', _MARK + 'x' * 9000, _SECRET],
    )
    with pytest.raises(ValueError) as exc_info:
        long_bad.check(allowed, 'final_observation')
    assert type(exc_info.value) is ValueError
    msg = str(exc_info.value)
    assert _MARK not in msg and _SECRET not in msg
    assert 'cited_sources[1]' in msg and 'cited_sources[2]' in msg
    assert 'episode_frame:47' in msg and 'final_observation' in msg

    satisfied_bad = GoalAssessment(
        verdict='satisfied', visible_facts=['Claimed clear'], goal_alignment='Matches goal',
        missing_or_contradicting='', cited_sources=[_MARK],
    )
    with pytest.raises(ValueError) as exc_info2:
        satisfied_bad.check(allowed, 'final_observation')
    msg2 = str(exc_info2.value)
    assert _MARK not in msg2 and 'cited_sources[0]' in msg2 and 'final_observation' in msg2 and 'satisfied' in msg2

    stale = GoalAssessment(
        verdict='satisfied', visible_facts=['Seen earlier'], goal_alignment='Matches earlier frame',
        missing_or_contradicting='', cited_sources=['episode_frame:47'],
    )
    with pytest.raises(ValueError) as exc_info3:
        stale.check(allowed, 'final_observation')
    assert 'cited_sources' in str(exc_info3.value) and 'final_observation' in str(exc_info3.value)

    # Compliant final evidence passes for satisfied and not_met.
    GoalAssessment(
        verdict='satisfied', visible_facts=['Victory screen shown'], goal_alignment='All goal criteria met',
        missing_or_contradicting='', cited_sources=['final_observation'],
    ).check(allowed, 'final_observation')
    GoalAssessment(
        verdict='not_met', visible_facts=['Still in hallway'], goal_alignment='Goal unmet',
        missing_or_contradicting='Goal marker missing.', cited_sources=['episode_frame:47', 'final_observation'],
    ).check(allowed, 'final_observation')


def test_format_verification_error_synthesizes_bounded_diagnostics_without_untrusted_text():
    # 1) GoalAssessment ValidationError: extra key, bad literal, overlong string, broken JSON.
    with pytest.raises(ValidationError) as extra_exc:
        GoalAssessment.model_validate({
            'verdict': 'not_met', 'visible_facts': ['Fact'], 'goal_alignment': 'Unmet',
            'missing_or_contradicting': 'Missing.', 'cited_sources': ['final_observation'],
            _MARK: 1, _PATH: 2,
        })
    extra_err = format_verification_error(extra_exc.value)
    assert _MARK not in extra_err and _PATH not in extra_err
    assert '2 extra top-level fields not permitted' in extra_err
    assert len(extra_err) <= MAX_VERIFICATION_ERROR_CHARS

    with pytest.raises(ValidationError) as long_exc:
        GoalAssessment.model_validate({
            'verdict': _MARK, 'visible_facts': ['Fact'],
            'goal_alignment': f'{_SECRET} ' + 'a' * 400,
            'missing_or_contradicting': 'Missing.', 'cited_sources': ['final_observation'],
        })
    long_err = format_verification_error(long_exc.value)
    assert _MARK not in long_err and _SECRET not in long_err
    assert 'verdict: invalid enum value' in long_err
    assert 'goal_alignment: string too long' in long_err

    with pytest.raises(ValidationError) as json_exc:
        GoalAssessment.model_validate_json(f'{{"broken": "{_SECRET}", "img": "{_IMG}"')
    json_err = format_verification_error(json_exc.value)
    assert _SECRET not in json_err and _IMG not in json_err
    assert 'invalid JSON payload' in json_err

    # 2) Nested extra key under GoalVerificationRecord.available_sources[0] + unknown Pydantic model.
    final_src = EvidenceSource(
        source_id='final_observation', kind='final_observation', role='final_post_release',
        is_final=True, capture_stage='post_release_refresh', turn_seq=2, run_elapsed_ms=3400,
        timebase='run_elapsed_ms', image_size=(96, 64),
    ).model_dump()
    final_src[_MARK] = 'bad'
    with pytest.raises(ValidationError) as rec_exc:
        GoalVerificationRecord.model_validate({
            'status': 'rejected', 'verified': False, 'verdict': 'not_met', 'actor_reported_done': True,
            'visible_facts': ['Fact'], 'goal_alignment': 'Unmet', 'missing_or_contradicting': 'Missing.',
            'cited_sources': ['final_observation'], 'available_sources': [final_src],
        })
    rec_err = format_verification_error(rec_exc.value)
    assert _MARK not in rec_err and 'available_sources[0]' in rec_err

    class SecretModel(BaseModel):
        model_config = ConfigDict(extra='forbid')
        secret_field: int

    with pytest.raises(ValidationError) as unknown_model_exc:
        SecretModel.model_validate({'secret_field': 'bad', _MARK: 1})
    unknown_err = format_verification_error(unknown_model_exc.value)
    assert 'SecretModel' not in unknown_err and 'secret_field' not in unknown_err and _MARK not in unknown_err

    # 3) Tool/provider/stream/transport/timeout/evidence/forged-ValueError/dynamic-class failures.
    cases = [
        (VisualResponseError(f'Expected function verify_goal_completion, got {_MARK!r}.',
                             reason_code='wrong_or_missing_tool_call'), 'unexpected or missing tool call', [_MARK]),
        (VisualResponseError(f'Expected verify_goal_completion tool call, got {_MARK}.'),
         'invalid tool response', [_MARK, 'unexpected']),
        (VisualStreamError(f'stream error {_IMG} {_SECRET}'), 'VisualStreamError', [_IMG, _SECRET]),
        (VisualRequestError(f'ChatCompletions failed (HTTP 429): {_SECRET} {_PATH}',
                            reason_code='provider_http_error', http_status=429), 'HTTP 429', [_SECRET, _PATH]),
        (VisualRequestError(f'rejected (invalid_function_parameters): {_MARK}',
                            reason_code='invalid_tool_schema'), 'invalid_tool_schema', [_MARK]),
        (CurlTransportTimeout(f'https://secret.invalid/{_SECRET}', phase='first_byte'), 'transport timeout (first_byte)', [_SECRET]),
        (CurlTransportError(f'https://secret.invalid/{_SECRET}', curl_exit_code=28), 'curl=28', [_SECRET]),
        (CurlHttpError(CurlResponse(body=f'{_SECRET} {_PATH}', status_code=502)), 'HTTP 502', [_SECRET, _PATH]),
        (CurlNetworkError(f'https://secret.invalid/{_PATH}', curl_exit_code=7, unsent=True), 'curl=7', [_PATH]),
        (OpenAITransportError(f'raw transport {_SECRET}'), 'OpenAITransportError', [_SECRET]),
        (TimeoutError(f'timed out on {_PATH}'), 'TimeoutError', [_PATH]),
        (EvidenceValidationError('final_observation: payload does not start with a valid JPEG header.'),
         'JPEG header', []),
        (EvidenceValidationError(f'untrusted evidence {_MARK} {_PATH}'), 'EvidenceValidationError', [_MARK, _PATH]),
        (ValueError(f'Goal verification cited unknown source_id(s): cited_sources[0]. Allowed source_ids=[{_MARK!r}].'),
         'cited_sources[0]', [_MARK]),
        (ValueError(f'raw value error {_SECRET} {_PATH} {_IMG}'), 'ValueError', [_SECRET, _PATH, _IMG]),
        (UnicodeEncodeError('utf-8', '\ud800', 0, 1, f'bad {_MARK}'), 'UnicodeError', [_MARK]),
        (json.JSONDecodeError(f'bad {_MARK}', f'{{"x":"{_SECRET}"}}', 1), 'JSONDecodeError', [_MARK, _SECRET]),
        (type(f'Dyn_{_MARK}_Err', (Exception,), {})(f'{_SECRET} {_PATH}'), 'UnknownError', [_MARK, _SECRET, _PATH]),
    ]
    for exc, expected, forbidden in cases:
        formatted = format_verification_error(exc)
        assert len(formatted) <= MAX_VERIFICATION_ERROR_CHARS
        assert expected in formatted, (exc, formatted)
        for token in forbidden:
            assert token not in formatted, (token, formatted)


@pytest.mark.parametrize('case', ['source_long', 'extra', 'tool', 'provider_http', 'stale'])
def test_repeated_failures_never_leak_into_row_receipt_detail_or_handoff_brief(tmp_path, case):
    base_good = dict(
        verdict='not_met', visible_facts=['No final marker'], goal_alignment='Target not shown',
        missing_or_contradicting='Target marker not visible.', cited_sources=['final_observation'],
    )
    bad = dict(base_good)
    tool_name = _TOOL
    if case == 'source_long':
        bad['cited_sources'] = [f'{_MARK}_{_PATH}_' + 'x' * 9000]
    elif case == 'extra':
        bad[_MARK] = _SECRET
    elif case == 'tool':
        tool_name = _MARK
    elif case == 'stale':
        bad.update(verdict='satisfied', missing_or_contradicting='', cited_sources=['episode_frame:47'])

    def responder(_call_num, _body):
        if case == 'provider_http':
            err_body = {'error': {'message': f'{_MARK} {_SECRET} {_PATH} {_IMG}'}}
            return CurlResponse(body=json.dumps(err_body), status_code=500)
        return _tool_resp(tool_name, bad)

    sent, camp, row, receipt, detail, brief = _run_chat_completions_flow(tmp_path, responder)
    expected_calls = 1 if case == 'provider_http' else 4
    assert len(sent) == expected_calls
    assert camp.stop == 'goal_verification_failed'
    assert receipt['status'] == detail['status'] == brief['status'] == 'unverified'
    assert receipt['goal_verification']['status'] == 'verification_failed'
    assert receipt['goal_verification']['verified'] is False
    assert detail['goal_verification'] == json.loads(json.dumps(receipt['goal_verification']))
    assert brief['goal_verification'] == receipt['goal_verification']
    assert brief['learning']['rounds'][-1]['error'] == row['error']
    assert detail['learning']['rounds'][-1]['error'] == row['error']

    # Verify zero leakage across retry headers, row, tool receipt, detail_file, and handoff brief.
    if len(sent) > 1:
        original = sent[0]['messages'][1]['content'][0]['text']
        for req in sent[1:]:
            retry_suffix = req['messages'][1]['content'][0]['text'][len(original):]
            header = retry_suffix.partition(_BEGIN)[0]
            assert _MARK not in header and _PATH not in header
            if case in ('source_long', 'stale'):
                assert 'cited_sources' in header and 'final_observation' in header

    serialized_surfaces = [
        row.get('error', ''),
        row.get('summary', ''),
        json.dumps(receipt['goal_verification']),
        json.dumps(receipt),
        json.dumps(detail),
        json.dumps(brief),
    ]
    for surface in serialized_surfaces:
        for forbidden in (_MARK, _SECRET, _PATH, _IMG):
            assert forbidden not in surface, (case, forbidden, surface)

    if case == 'stale':
        assert 'final_observation' in row['error']
    elif case == 'source_long':
        assert 'cited_sources[0]' in row['error'] and 'final_observation' in row['error']
    elif case == 'extra':
        assert 'extra' in row['error']
    elif case == 'tool':
        assert 'VisualResponseError' in row['error']
    elif case == 'provider_http':
        assert 'HTTP 500' in row['error']


def test_compliant_final_evidence_passes_and_repaired_retry_reaches_verified_in_detail_and_brief(tmp_path):
    bad = dict(
        verdict='satisfied', visible_facts=['Final marker visible'], goal_alignment='Goal met',
        missing_or_contradicting='', cited_sources=[_MARK + 'x' * 9000],
    )
    good_satisfied = dict(
        verdict='satisfied', visible_facts=['Completion banner visible on final frame'],
        goal_alignment='Every requirement of the original goal is met.',
        missing_or_contradicting='', cited_sources=['final_observation'],
    )

    # First attempt cites an invalid long source, second attempt repairs with final_observation -> verified.
    sent, camp, row, receipt, detail, brief = _run_chat_completions_flow(
        tmp_path,
        lambda call_num, _body: _tool_resp(_TOOL, bad if call_num == 1 else good_satisfied),
    )
    assert len(sent) == 2
    assert camp.stop == 'goal_verified'
    assert receipt['status'] == detail['status'] == brief['status'] == 'success'
    assert receipt['goal_verification']['status'] == 'verified'
    assert receipt['goal_verification']['verified'] is True
    assert receipt['goal_verification']['cited_sources'] == ['final_observation']
    assert detail['goal_verification']['verified'] is True
    assert brief['goal_verification']['verified'] is True
    assert brief['learning']['rounds'][-1]['goal_verification']['verified'] is True
    for surface in (json.dumps(detail), json.dumps(brief)):
        assert _MARK not in surface


def test_evidence_error_expiry_cancel_advisor_error_and_forged_receipt_preserve_distinctions(tmp_path, monkeypatch):
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    episode = _make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)])

    # 1) Historical-only session_final_frame -> missing_evidence, never calls verifier.
    camp_hist, _ = _make_campaign(tmp_path)
    res_hist = _make_done_result(final_observation=_session_final_obs())
    camp_hist.complete(_make_actor(episode), res_hist, {}, lambda: (_ for _ in ()).throw(AssertionError('unused')))
    brief_hist = handoff(dict(res_hist.to_tool_payload(), assistance={}, learning=camp_hist.payload()), tmp_path)
    detail_hist = json.loads(Path(brief_hist['detail_file']).read_text(encoding='utf-8'))
    assert brief_hist['status'] == detail_hist['status'] == 'unverified'
    assert brief_hist['goal_verification']['status'] == detail_hist['goal_verification']['status'] == 'missing_evidence'

    # 2) Corrupted JPEG -> verification_failed with known JPEG header error preserved.
    bad_jpg = base64.b64encode(b'not-a-jpeg').decode('ascii')
    camp_ev, _ = _make_campaign(tmp_path)
    res_ev = _make_done_result(final_observation=_post_release_obs(bad_jpg))
    camp_ev.complete(_make_actor(episode), res_ev, {}, lambda: (_ for _ in ()).throw(AssertionError('unused')))
    brief_ev = handoff(dict(res_ev.to_tool_payload(), assistance={}, learning=camp_ev.payload()), tmp_path)
    detail_ev = json.loads(Path(brief_ev['detail_file']).read_text(encoding='utf-8'))
    assert brief_ev['status'] == detail_ev['status'] == 'unverified'
    assert brief_ev['goal_verification']['status'] == 'verification_failed'
    assert 'JPEG header' in brief_ev['goal_verification']['error']
    assert 'JPEG header' in detail_ev['goal_verification']['error']

    # 3) StructuredReviewExpired -> verification_expired (distinct from verification_failed) and closes client.
    camp_exp, _ = _make_campaign(tmp_path)
    res_exp = _make_done_result(final_observation=_post_release_obs())
    exp_client = _StubVerifierClient(lambda _: (_ for _ in ()).throw(StructuredReviewExpired()))
    camp_exp.complete(_make_actor(episode), res_exp, {}, lambda: exp_client)
    assert exp_client.closed and camp_exp.stop == 'goal_verification_expired'
    brief_exp = handoff(dict(res_exp.to_tool_payload(), assistance={}, learning=camp_exp.payload()), tmp_path)
    detail_exp = json.loads(Path(brief_exp['detail_file']).read_text(encoding='utf-8'))
    assert brief_exp['status'] == detail_exp['status'] == 'unverified'
    assert brief_exp['goal_verification']['status'] == detail_exp['goal_verification']['status'] == 'verification_expired'

    # 4) CancellationRequested -> verification_cancelled / stopped and closes client.
    camp_can, _ = _make_campaign(tmp_path)
    res_can = _make_done_result(final_observation=_post_release_obs())
    can_client = _StubVerifierClient(lambda _: (_ for _ in ()).throw(CancellationRequested('cancelled')))
    camp_can.complete(_make_actor(episode), res_can, {}, lambda: can_client)
    assert can_client.closed and camp_can.stop == 'goal_verification_cancelled'
    brief_can = handoff(dict(res_can.to_tool_payload(), assistance={}, learning=camp_can.payload()), tmp_path)
    assert brief_can['status'] == 'stopped'
    assert brief_can['goal_verification']['status'] == 'verification_cancelled'

    # 5) Advisor error with raw secret does not echo raw text into goal_verification/summary.
    camp_adv, _ = _make_campaign(tmp_path)
    res_adv = _make_done_result(final_observation=_post_release_obs())
    camp_adv.complete(_make_actor(episode), res_adv, {'error': f'{_SECRET} {_PATH}'},
                      lambda: (_ for _ in ()).throw(AssertionError('unused')))
    assert camp_adv.stop == 'advisor_error'
    assert camp_adv.rounds[-1]['goal_verification']['status'] == 'skipped'
    assert _SECRET not in json.dumps(camp_adv.rounds[-1]['goal_verification'])
    assert _PATH not in camp_adv.rounds[-1]['summary']

    # 6) Forged stored goal_verification with unknown extra key fails closed without reflecting key.
    forged = {
        'status': 'success', 'actor_status': 'completed', 'summary': 'Done',
        'steps_executed': 1, 'llm_turns': 1, 'elapsed_ms': 100, 'trace': [], 'assistance': {},
        'goal_verification': {
            'status': 'verified', 'verified': True, 'verdict': 'satisfied',
            'actor_reported_done': True, 'visible_facts': ['x'], 'goal_alignment': 'y',
            'cited_sources': ['final_observation'], 'available_sources': [], _MARK: _SECRET,
        },
        'learning': {'loaded': {'application': 'c' * 64}, 'stop': 'goal_verified', 'rounds': [{'round': 1, 'status': 'verified'}]},
    }
    brief_forged = handoff(forged, tmp_path)
    detail_forged = json.loads(Path(brief_forged['detail_file']).read_text(encoding='utf-8'))
    assert brief_forged['status'] == detail_forged['status'] == 'unverified'
    assert brief_forged['goal_verification']['status'] == 'verification_failed'
    assert _MARK not in json.dumps(brief_forged) and _SECRET not in json.dumps(brief_forged)
    assert _MARK not in json.dumps(detail_forged) and _SECRET not in json.dumps(detail_forged)
