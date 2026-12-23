"""Offline regressions for safe cancellation reason capture and truncated grounding rejection counts."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_client
from src.computer_use.fast_actor.learning import (
    campaign as campaign_module,
    review_diagnostics,
    review_grounding_classify as ground,
)
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewTrace
from src.computer_use.fast_actor.turn_control import RunCancellation
from src.computer_use.human_guard import HumanInputGuard, HumanInterruptToken
from src.runtime_cancellation import CancellationRequested
from tests.debrief_receipt_test_helpers import (
    CANARY,
    CurlHttpTransport,
    CurlResponse,
    FastActorConfig,
    OpenAIResponsesFastVisionClient,
    PRIOR_PROGRESS_PLACE,
    TOOL,
    build_campaign,
    chat_tool_response,
    handoff,
    make_debrief,
    run_with_transport,
)
from tests.test_computer_use_goal_verification import _B64_FINAL_54

_CRED = NS(base_url='https://offline.invalid/v1', headers={})


@pytest.mark.parametrize('point', ['debrief', 'study', 'meter', 'publish', 'unobserved', 'init', 'entry', 'exit'])
@pytest.mark.parametrize('fail', ['clean', 'once', 'always'])
def test_token_reason_read_fault_never_overrides_cancellation_or_resamples(tmp_path, point, fail):
    armed, changes, reads, calls, closes = [], [], [], [], []

    class _Token(HumanInterruptToken):
        @property
        def reason(self):
            if armed:
                reads.append('late' if changes else 'early')
                if fail == 'always' or (fail == 'once' and len(reads) == 1):
                    raise LookupError(CANARY)
            return super().reason

    c, actor, result, saves, _ = build_campaign(
        has_resource=point != 'meter',
        study_pages={100: ('Page', 'image/jpeg', _B64_FINAL_54)} if point == 'study' else None,
    )
    c.run.token = _Token()
    c.cancel = RunCancellation(Event(), c.run.token)
    actor.human_guard = HumanInputGuard(enable_os_hooks=False)
    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    orig_close, orig_export = client.close, StructuredReviewTrace.to_receipt

    def _interrupt(*_a, **_kw):
        armed.append(True)
        raise CancellationRequested(CANARY)

    def _expire_later(at: str):
        if armed and not changes:
            changes.append(at)
            c.review_cancel.deadline = 0

    def _export(trace):
        _expire_later('export')
        return orig_export(trace)

    def _close():
        closes.append(True)
        orig_close()
        _expire_later('close')
        if point not in ('entry', 'exit'):
            raise OSError(CANARY)

    @contextmanager
    def _guard_boundary(*_a, **_kw):
        if point == 'exit':
            yield
        _interrupt()

    def _request(_self, **kwargs):
        name = json.loads(kwargs['body'])['tools'][0]['function']['name']
        calls.append(name)
        if point in ('publish', 'exit') or (point == 'meter' and name == TOOL):
            return chat_tool_response(name, make_debrief())
        _interrupt()

    if point in ('entry', 'exit'):
        actor.human_guard = NS(session=_guard_boundary)
    if point == 'publish':
        c._publish_review = _interrupt
    if point == 'unobserved':
        client.structured_review = _interrupt
    client.close = _close

    with (
        patch.object(vision_client, 'resolve_provider_request_credentials', return_value=_CRED),
        patch.object(campaign_module, 'report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _request),
        patch.object(StructuredReviewTrace, 'to_receipt', _export),
    ):
        c.complete(actor, result, {}, lambda: (_interrupt() if point == 'init' else client))

    _, restored = c.memory.acquire_strategy(c.scene, c.options)
    brief = handoff(
        dict(status=result.status, actor_status=result.status, summary='offline',
             learning=c.payload(), trace=[], assistance={}),
        tmp_path,
    )
    detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    row = detail['learning']['rounds'][-1]
    state, diag = row['review_state'], row['review_diagnostics']

    expected_calls = {'init': [], 'entry': [], 'unobserved': [], 'study': ['read_control_labels'],
                      'meter': [TOOL, 'identify_meter']}.get(point, [TOOL])
    assert calls == expected_calls and len(closes) == int(point not in ('init', 'entry'))
    assert saves == ([174, 175] if point == 'exit' else [174]) and restored.number == saves[-1]
    assert PRIOR_PROGRESS_PLACE in restored.places and ('review' in row) == (point == 'exit')
    assert 'uncommitted_review' not in row and CANARY not in json.dumps([detail, brief])
    assert 'attempt_errors' not in json.dumps(brief)
    assert bool(diag.get('client_close_error')) == (point not in ('init', 'entry', 'exit'))
    assert c.stop == 'review_interrupted' == state['interruption'] == diag['interruption'] == brief['learning']['stop']
    assert not diag.get('final_failure') and reads == ['early']
    assert bool(diag.get('diagnostic_errors')) == (fail != 'clean')


@pytest.mark.parametrize('signal_kind,expected_stop', [
    ('cancel', 'review_cancelled'),
    ('expired', 'review_expired'),
])
def test_token_reason_fault_still_preserves_observable_cancel_or_expiry_priority(tmp_path, signal_kind, expected_stop):
    armed, reads = [], []

    class _Token(HumanInterruptToken):
        @property
        def reason(self):
            if armed:
                reads.append(1)
                raise LookupError(CANARY)
            return super().reason

    c, actor, result, saves, _ = build_campaign()
    c.run.token = _Token()
    evt = Event()
    c.cancel = RunCancellation(evt, c.run.token)

    def _request(_self, **_kw):
        armed.append(True)
        if signal_kind == 'cancel':
            evt.set()
        else:
            c.review_cancel.deadline = 0
        raise CancellationRequested(CANARY)

    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    with (
        patch.object(vision_client, 'resolve_provider_request_credentials', return_value=_CRED),
        patch.object(campaign_module, 'report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _request),
    ):
        c.complete(actor, result, {}, lambda: client)

    row = c.rounds[-1]
    assert c.stop == expected_stop == row['review_state']['interruption']
    assert reads == [1] and saves == [174] and row['review_diagnostics'].get('diagnostic_errors')


@pytest.mark.parametrize('field', ['alarm', 'frame'])
@pytest.mark.parametrize('n', [1, 8, 9, 12])
@pytest.mark.parametrize('fault_mode', ['none', 'bound', 'classifier'])
def test_grounding_rejection_preserves_total_count_and_truncation_past_eight_items(tmp_path, field, n, fault_mode):
    body = make_debrief(evidence=CANARY)
    if field == 'alarm':
        body['false_alarms'] = list(range(700, 700 + n))
        paths = [f'false_alarms[{i}]' for i in range(n)]
    else:
        body['encounters'] = [dict(body['encounters'][0], first=700 + 2 * i, last=701 + 2 * i) for i in range(n // 2)]
        if n % 2:
            body['evidence_frame'] = 900
        paths = (['evidence_frame'] if n % 2 else []) + [
            f'encounters[{i}].{k}' for i in range(n // 2) for k in ('first', 'last')
        ]

    patches = []
    if fault_mode == 'bound':
        patches.append(patch.object(ground, 'bound_issue_dicts', side_effect=LookupError(CANARY)))
    elif fault_mode == 'classifier':
        target = 'classify_proven_grounding_issues' if field == 'alarm' else 'classify_debrief_check_rejection'
        patches.append(patch.object(review_diagnostics, target, side_effect=LookupError(CANARY)))

    c, brief, detail, saves, sent, restored = run_with_transport(
        tmp_path, lambda *_a: chat_tool_response(TOOL, body), extra_patches=patches,
    )
    row = detail['learning']['rounds'][-1]
    diag = row['review_diagnostics']
    entries = [*diag['calls'][0]['attempt_errors'], diag['final_failure']]
    assert sent == 4 and len(entries) == 5 and saves == [174] and restored.number == 174
    assert c.stop == 'review_failed' and 'review' not in row and 'uncommitted_review' not in row
    assert CANARY not in json.dumps([brief, detail]) and 'attempt_errors' not in json.dumps(brief)
    assert all([i['path'] for i in e['issues']] == paths[:8] for e in entries)
    assert [e.get('error_count') for e in entries] == [n] * 5
    assert [bool(e.get('truncated')) for e in entries] == [n > 8] * 5
    assert bool(diag.get('diagnostic_errors')) == (fault_mode != 'none')
    if n > 1:
        assert f'(+{n - 1} more)' in row['error']


@pytest.mark.parametrize('second_mode', ['repair', 'limit_429'])
def test_over_limit_grounding_rejection_still_allows_repair_and_mixed_429(tmp_path, second_mode):
    bad = make_debrief(evidence=CANARY)
    bad['false_alarms'] = list(range(700, 712))

    def _responder(idx, _kw, _c):
        if idx == 0:
            return chat_tool_response(TOOL, bad)
        if second_mode == 'repair':
            return chat_tool_response(TOOL, make_debrief())
        return CurlResponse(status_code=429, body=json.dumps({'error': {'message': CANARY}}))

    c, brief, detail, saves, sent, restored = run_with_transport(
        tmp_path,
        _responder,
        extra_patches=[patch.object(ground, 'bound_issue_dicts', side_effect=LookupError(CANARY))],
    )
    row = detail['learning']['rounds'][-1]
    diag = row['review_diagnostics']
    first_err = diag['calls'][0]['attempt_errors'][0]
    assert sent == 2 and first_err['error_count'] == 12 and first_err['truncated'] is True
    assert len(first_err['issues']) == 8 and diag.get('diagnostic_errors')
    assert CANARY not in json.dumps([brief, detail])
    if second_mode == 'repair':
        assert c.stop == 'round_budget' and saves == [174, 175] and restored.number == 175
    else:
        assert c.stop == 'review_failed' and saves == [174] and diag['final_failure']['http_status'] == 429
