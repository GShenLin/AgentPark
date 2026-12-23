"""Offline regression tests for per-invocation close-error handoff across sequential whole-round reviews."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_client as vc, vision_ws as vw
from src.computer_use.fast_actor.learning import campaign as campaign_module
from src.providers.curl_transport import CurlHttpTransport, CurlResponse
from src.runtime_cancellation import CancellationRequested
from tests.debrief_receipt_test_helpers import (
    FastActorConfig,
    PRIOR_PROGRESS_PLACE,
    TOOL,
    build_campaign,
    chat_tool_response,
    handoff,
    make_debrief,
    sse_tool_response,
)
from tests.test_computer_use_goal_verification import _B64_FINAL_54

_FLAG = 'SYNTHETIC_MULTI_CLOSE_5356'
_CRED = NS(base_url='https://offline.invalid/v1', headers={})
_SEQUENCES = {
    'alone': (TOOL,),
    'study_debrief': ('read_control_labels', TOOL),
    'debrief_meter': (TOOL, 'identify_meter'),
    'study_debrief_meter': ('read_control_labels', TOOL, 'identify_meter'),
}


def _run_multi_ws(tmp_path: Path, sequence: str, last: str, fault_sockets: tuple[int, ...], *, client_cls=None):
    phases = _SEQUENCES[sequence]
    expected = [phases[0], *phases]
    camp, actor, result, saves, _ = build_campaign(
        has_resource='identify_meter' not in phases,
        study_pages={100: ('Page', 'image/jpeg', _B64_FINAL_54)} if 'read_control_labels' in phases else None,
    )
    cls = client_cls or vc.OpenAIResponsesFastVisionClient
    client = cls(FastActorConfig(use_websocket=True), provider_config=dict(type='openai', responsesWebSocket=True))
    created, sent, closes, faults, progress = [], [], [], [], []

    def open_connection(**_kw):
        idx = len(created) + 1
        created.append(idx)

        def send(payload):
            sent.append(json.loads(payload)['tools'][0]['name'])

        def recv(**_kw):
            if len(sent) == 1:
                return json.dumps(dict(type='response.incomplete', response=dict(status='incomplete')))
            if len(sent) == len(expected):
                if last == 'limit':
                    return json.dumps(dict(type='error', error=dict(status_code=429, code='rate_limit_exceeded', message=_FLAG)))
                if last == 'cancel':
                    camp.cancel.set()
                    return json.dumps(dict(type='response.created'))
            name = sent[-1]
            content = {
                TOOL: make_debrief(),
                'read_control_labels': dict(labels=[]),
                'identify_meter': dict(evidence='No bar visible.', player_bar=None),
            }[name]
            return sse_tool_response(name, content).body.split('data: ', 1)[1].strip()

        def close():
            closes.append(idx)
            if idx in fault_sockets:
                faults.append(idx)
                raise RuntimeError(_FLAG)

        return NS(send=send, recv=recv, close=close)

    with (
        patch.object(vc, 'resolve_provider_request_credentials', lambda *_: _CRED),
        patch.object(vw, 'open_responses_websocket', open_connection),
        patch.object(campaign_module, 'report_tool_progress', lambda ev, **_kw: progress.append(ev['state'])),
        patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')),
    ):
        camp.complete(actor, result, {}, lambda: client)

    brief = handoff(
        dict(status=result.status, actor_status=result.status, summary='offline',
             learning=camp.payload(), trace=[], assistance={}),
        tmp_path,
    )
    detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    _, restored = camp.memory.acquire_strategy(camp.scene, camp.options)
    assert _FLAG not in json.dumps([camp.rounds, detail, brief])
    assert closes == created and len(set(created)) == len(created)
    assert faults == list(fault_sockets)
    assert client.consume_close_error() is None
    assert PRIOR_PROGRESS_PLACE in restored.places
    row = detail['learning']['rounds'][-1]
    assert 'uncommitted_review' not in row
    return camp, row, saves, restored, sent, progress


@pytest.mark.parametrize('sequence,expected_source', [
    ('study_debrief', ('read_control_labels', 'study_read')),
    ('debrief_meter', ('debrief_episode', 'debrief_review')),
    ('study_debrief_meter', ('read_control_labels', 'study_read')),
])
@pytest.mark.parametrize('last', ['ok', 'limit', 'cancel'])
def test_first_invocation_close_error_preserved_and_attributed_across_subsequent_reviews(
    tmp_path, sequence, expected_source, last,
):
    camp_clean, row_clean, _, _, _, progress_clean = _run_multi_ws(tmp_path / 'clean', sequence, last, ())
    camp, row, saves, restored, sent, progress = _run_multi_ws(tmp_path / 'fault1', sequence, last, (1,))
    diag = row['review_diagnostics']
    state = row['review_state']
    src_call, src_stage = expected_source

    assert diag != row_clean['review_diagnostics']
    assert sent[0] == src_call
    assert diag['calls'][0]['client_close_error'] == {
        'stage': 'client_close', 'kind': 'close_error',
        'error_type': 'RuntimeError', 'reason': 'client_close_failed',
        'source_call': src_call, 'source_stage': src_stage,
    }
    assert diag['call_close_errors'] == [diag['calls'][0]['client_close_error']]
    assert all('client_close_error' not in c for c in diag['calls'][1:])

    if last == 'ok':
        assert camp_clean.stop == 'round_budget' and 'mission_reviewed' in progress_clean
        assert camp.stop == 'review_failed' and 'mission_reviewed' not in progress
        assert state['committed'] is True and state['close_failed'] is True
        assert saves == [174, 175] and restored.number == 175
        assert diag['outcome'] == 'close_failed'
        assert diag['final_failure']['source_call'] == src_call
        assert diag['final_failure']['source_stage'] == src_stage
    elif last == 'limit':
        assert camp.stop == 'review_failed' and saves == [174] and restored.number == 174
        assert state['committed'] is False
        assert diag['final_failure']['http_status'] == 429
    else:
        assert camp.stop == 'review_cancelled' and saves == [174] and restored.number == 174
        assert state['committed'] is False and 'final_failure' not in diag and 'error' not in row


def test_both_first_and_final_socket_close_errors_preserved_without_losing_commit(tmp_path):
    camp, row, saves, restored, _sent, progress = _run_multi_ws(tmp_path, 'study_debrief', 'ok', (1, 2))
    diag = row['review_diagnostics']
    assert camp.stop == 'review_failed' and 'mission_reviewed' not in progress
    assert row['review_state']['committed'] is True and row['review_state']['close_failed'] is True
    assert saves == [174, 175] and restored.number == 175
    assert diag['final_failure']['stage'] == 'client_close' and diag['final_failure']['error_type'] == 'RuntimeError'
    assert diag['calls'][0]['client_close_error']['source_call'] == 'read_control_labels'
    assert diag['call_close_errors'][0]['source_stage'] == 'study_read'


def test_handoff_reader_fault_and_weird_bool_close_error_do_not_break_subsequent_review(tmp_path):
    for mode in ('reader_raises', 'false_bool'):
        reads = [0]
        truth = [0]

        class _WeirdClose(RuntimeError):
            def __bool__(self):
                truth[0] += 1
                return False

        class _CustomClient(vc.OpenAIResponsesFastVisionClient):
            def consume_close_error(self):
                reads[0] += 1
                err = super().consume_close_error()
                if reads[0] == 1:
                    if mode == 'reader_raises':
                        raise LookupError(_FLAG)
                    return _WeirdClose(_FLAG) if err is not None else None
                return err

        camp, row, saves, restored, sent, _ = _run_multi_ws(
            tmp_path / mode, 'study_debrief', 'limit', (1,), client_cls=_CustomClient,
        )
        diag = row['review_diagnostics']
        assert sent == ['read_control_labels', 'read_control_labels', TOOL]
        assert camp.stop == 'review_failed' and saves == [174] and restored.number == 174
        assert diag['final_failure']['http_status'] == 429
        assert truth[0] == 0
        expected_reason = 'close_error_read_failed' if mode == 'reader_raises' else 'client_close_failed'
        assert diag['call_close_errors'][0]['reason'] == expected_reason
        assert diag['call_close_errors'][0]['source_call'] == 'read_control_labels'


@pytest.mark.parametrize('sequence', ['single', 'final'])
@pytest.mark.parametrize('term', ['ok', '429', 'cancel', 'save'])
@pytest.mark.parametrize('mode,expected_reason', [
    ('direct', 'client_close_failed'),
    ('pending', 'client_close_failed'),
    ('getter', 'close_error_read_failed'),
    ('reader', 'close_error_read_failed'),
])
def test_same_lookup_error_distinguishes_final_close_vs_read_source_in_detail_and_brief(
    tmp_path, sequence, term, mode, expected_reason,
):
    study = sequence == 'final'
    flow = ['read_control_labels', TOOL] if study else [TOOL]

    def _save(_rev, snap, _saves):
        if snap.number == 175 and term == 'save':
            raise OSError(_FLAG)

    camp, actor, result, saves, _ = build_campaign(
        save_hook=_save,
        study_pages={100: ('Page', 'image/jpeg', _B64_FINAL_54)} if study else None,
    )
    events, sent, progress = [], [], []

    class _SourceClient(vc.OpenAIResponsesFastVisionClient):
        def close(self):
            events.append('close')
            super().close()
            if mode == 'direct':
                raise LookupError(_FLAG)

        @property
        def consume_close_error(self):
            events.append('get')
            at_final = len(sent) == len(flow)
            if at_final and mode == 'getter':
                raise LookupError(_FLAG)

            def _consume():
                events.append('read')
                if at_final and mode == 'reader':
                    raise LookupError(_FLAG)
                if at_final and mode == 'pending':
                    return LookupError(_FLAG)
                return super(_SourceClient, self).consume_close_error()

            return _consume

    client = _SourceClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})

    def _request(_self, *, body, **_kw):
        name = json.loads(body)['tools'][0]['function']['name']
        sent.append(name)
        if name == 'read_control_labels':
            return chat_tool_response(name, dict(labels=[]))
        if term == '429':
            return CurlResponse(status_code=429, body=json.dumps(dict(error=dict(message=_FLAG))))
        if term == 'cancel':
            camp.cancel.set()
            raise CancellationRequested(_FLAG)
        return chat_tool_response(name, make_debrief(evidence=_FLAG if term == 'save' else 'clean'))

    with (
        patch.object(vc, 'resolve_provider_request_credentials', lambda *_: _CRED),
        patch.object(CurlHttpTransport, 'request', _request),
        patch.object(campaign_module, 'report_tool_progress', lambda ev, **_kw: progress.append(ev['state'])),
    ):
        camp.complete(actor, result, {}, lambda: client)

    brief = handoff(
        dict(status=result.status, actor_status=result.status, summary='offline',
             learning=camp.payload(), trace=[], assistance={}),
        tmp_path,
    )
    detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert _FLAG not in json.dumps([brief, detail, camp.rounds])
    assert events.count('close') == 1 and events.count('get') == len(flow) - int(mode == 'direct')
    assert events.count('read') == events.count('get') - int(mode == 'getter')

    row = detail['learning']['rounds'][-1]
    b_row = brief['learning']['rounds'][-1]
    state, diag = row['review_state'], row['review_diagnostics']
    final = diag.get('final_failure', {})
    assert 'uncommitted_review' not in row and sent == flow

    if term == 'ok':
        assert camp.stop == 'review_failed' and saves == [174, 175] and progress == ['reviewing']
        assert state['committed'] is True and state['close_failed'] is True
        assert final['stage'] == 'client_close' and final['error_type'] == 'LookupError'
        assert final['reason'] == expected_reason == state['reason'] == b_row['review_state']['reason']
        assert expected_reason in row['error'] and expected_reason in b_row['error']
        assert 'source_call' not in final and 'source_stage' not in final
    else:
        assert saves == [174] and state['committed'] is False
        assert diag['client_close_error']['reason'] == expected_reason
        if term == '429':
            assert final['http_status'] == 429
        elif term == 'save':
            assert final['stage'] == 'save_strategy' and final['error_type'] == 'OSError'
        else:
            assert camp.stop == 'review_cancelled' and not final and 'error' not in row


def test_prior_close_error_and_final_read_fault_coexist_with_distinct_reasons(tmp_path):
    reads = [0]

    class _FinalReaderClient(vc.OpenAIResponsesFastVisionClient):
        def consume_close_error(self):
            reads[0] += 1
            if reads[0] == 2:
                raise LookupError(_FLAG)
            return super().consume_close_error()

    camp, row, saves, restored, _sent, progress = _run_multi_ws(
        tmp_path, 'study_debrief', 'ok', (1,), client_cls=_FinalReaderClient,
    )
    diag = row['review_diagnostics']
    final = diag['final_failure']
    assert camp.stop == 'review_failed' and saves == [174, 175] and restored.number == 175
    assert progress == ['reviewing'] and row['review_state']['reason'] == 'close_error_read_failed'
    assert final['stage'] == 'client_close' and final['error_type'] == 'LookupError'
    assert final['reason'] == 'close_error_read_failed'
    assert 'source_call' not in final and 'source_stage' not in final
    assert diag['calls'][0]['client_close_error']['reason'] == 'client_close_failed'
    assert diag['calls'][0]['client_close_error']['source_call'] == 'read_control_labels'
    assert diag['call_close_errors'][0]['source_stage'] == 'study_read'

