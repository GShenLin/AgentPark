"""Offline regressions for pre-export cancellation attribution and single-pass grounding extraction."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor.learning import review_diagnostics, review_grounding_classify
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewTrace
from src.runtime_cancellation import CancellationRequested
from tests.debrief_receipt_test_helpers import (
    CurlHttpTransport,
    FastActorConfig,
    OpenAIResponsesFastVisionClient,
    PRIOR_PROGRESS_PLACE,
    TOOL,
    build_campaign,
    chat_tool_response,
    handoff,
    make_debrief,
)
from tests.test_computer_use_goal_verification import _B64_FINAL_54

_FA = 'src.computer_use.fast_actor.'
_MARK = 'SYNTHETIC_TRACE_ORDER_D77E'
_CRED = NS(base_url='https://example.invalid/v1', headers={})


def _new_client():
    return OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})


def _assert_clean_handoff(campaign, res, tmp_path: Path) -> dict:
    brief = handoff(
        dict(status=res.status, actor_status=res.status, summary='offline',
             learning=campaign.payload(), trace=[], assistance={}),
        tmp_path,
    )
    raw = Path(brief['detail_file']).read_text(encoding='utf-8')
    brief_json = json.dumps(brief)
    assert _MARK not in raw and _MARK not in brief_json and 'attempt_errors' not in brief_json
    return json.loads(raw)


@pytest.mark.parametrize('initial,expected', [
    ('unknown', 'review_interrupted'),
    ('expired', 'review_expired'),
    ('cancel', 'review_cancelled'),
])
@pytest.mark.parametrize('late', ['same', 'drift'])
@pytest.mark.parametrize('export_fault', [False, True])
def test_debrief_cancellation_reason_captured_before_trace_export(tmp_path, initial, expected, late, export_fault):
    campaign, actor, res, saves, _ = build_campaign()
    counts = dict(requests=0, closed=0)
    client = _new_client()
    orig_close = client.close

    def _close():
        counts['closed'] += 1
        orig_close()

    client.close = _close
    orig_to_receipt = StructuredReviewTrace.to_receipt

    def _export(self):
        if late == 'drift':
            if initial == 'expired':
                campaign.cancel.set()
            else:
                campaign.review_cancel.deadline = 0
        if export_fault:
            raise LookupError(_MARK)
        return orig_to_receipt(self)

    def _fake_request(*_a, **_kw):
        counts['requests'] += 1
        if initial == 'expired':
            campaign.review_cancel.deadline = 0
        elif initial == 'cancel':
            campaign.cancel.set()
        raise CancellationRequested(_MARK)

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
        patch.object(StructuredReviewTrace, 'to_receipt', _export),
    ):
        campaign.complete(actor, res, {}, lambda: client)

    _, restored = campaign.memory.acquire_strategy(campaign.scene, campaign.options)
    detail = _assert_clean_handoff(campaign, res, tmp_path)
    row = detail['learning']['rounds'][-1]
    assert campaign.stop == expected == row['review_state']['interruption']
    assert counts == {'requests': 1, 'closed': 1}
    assert saves == [174] and restored.number == 174 and PRIOR_PROGRESS_PLACE in restored.places
    assert 'review' not in row and 'uncommitted_review' not in row
    if initial == 'expired' and late == 'drift':
        assert campaign.cancel.is_set() is True
    if export_fault:
        assert row['review_diagnostics'].get('diagnostic_errors')


@pytest.mark.parametrize('phase_kind', ['study', 'meter'])
@pytest.mark.parametrize('initial,expected', [
    ('unknown', 'review_interrupted'),
    ('expired', 'review_expired'),
])
def test_study_and_meter_cancellation_reasons_captured_before_trace_export(tmp_path, phase_kind, initial, expected):
    campaign, actor, res, saves, _ = build_campaign(
        has_resource=phase_kind != 'meter',
        study_pages={100: ('Page', 'image/jpeg', _B64_FINAL_54)} if phase_kind == 'study' else None,
    )
    sent = []
    orig_to_receipt = StructuredReviewTrace.to_receipt

    def _export(self):
        if self.name == ('read_control_labels' if phase_kind == 'study' else 'identify_meter'):
            if initial == 'expired':
                campaign.cancel.set()
            else:
                campaign.review_cancel.deadline = 0
        return orig_to_receipt(self)

    def _fake_request(_self, **kw):
        raw = kw.get('body') or kw.get('payload_json') or kw.get('json_body')
        parsed = json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw) if isinstance(raw, (str, bytes)) else raw
        name = parsed['tools'][0]['function']['name']
        sent.append(name)
        if phase_kind == 'meter' and name == TOOL:
            return chat_tool_response(TOOL, make_debrief())
        if initial == 'expired':
            campaign.review_cancel.deadline = 0
        raise CancellationRequested(_MARK)

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
        patch.object(StructuredReviewTrace, 'to_receipt', _export),
    ):
        campaign.complete(actor, res, {}, _new_client)

    detail = _assert_clean_handoff(campaign, res, tmp_path)
    row = detail['learning']['rounds'][-1]
    assert campaign.stop == expected == row['review_state']['interruption']
    assert saves == [174] and 'review' not in row and 'uncommitted_review' not in row
    expected_stage = 'study_read' if phase_kind == 'study' else 'meter_identification'
    assert row['review_state']['stage'] == expected_stage
    if initial == 'expired':
        assert campaign.cancel.is_set() is True


@pytest.mark.parametrize('kind,mutation,extract_name,expected_path', [
    ('alarm', {'false_alarms': [200]}, 'extract_safe_proven_items', 'false_alarms[0]'),
    ('frame', {'evidence_frame': 9999}, 'extract_debrief_check_items', 'evidence_frame'),
])
def test_grounding_rejection_extracts_once_per_attempt_and_isolates_extractor_fault(
    tmp_path, kind, mutation, extract_name, expected_path,
):
    for fail_extract in (False, True):
        campaign, actor, res, saves, _ = build_campaign()
        extract_calls = [0]
        request_calls = [0]
        orig_extract = getattr(review_grounding_classify, extract_name)

        def _wrapped_extract(*args, **kwargs):
            extract_calls[0] += 1
            if fail_extract:
                raise LookupError(_MARK)
            return orig_extract(*args, **kwargs)

        def _fake_request(*_a, **_kw):
            request_calls[0] += 1
            data = make_debrief(evidence=_MARK)
            data.update(mutation)
            return chat_tool_response(TOOL, data)

        with (
            patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
            patch(_FA + 'learning.campaign.report_tool_progress'),
            patch.object(CurlHttpTransport, 'request', _fake_request),
            patch.object(review_diagnostics, extract_name, _wrapped_extract),
            patch.object(review_grounding_classify, extract_name, _wrapped_extract),
        ):
            campaign.complete(actor, res, {}, _new_client)

        detail = _assert_clean_handoff(campaign, res, tmp_path / f'{kind}_{fail_extract}')
        row = detail['learning']['rounds'][-1]
        diag = row['review_diagnostics']
        assert request_calls[0] == 4 and extract_calls[0] == 4 and saves == [174]
        assert diag['final_failure']['stage'] == 'grounding_validation'
        assert diag['final_failure']['error_type'] == 'ValueError'
        if fail_extract:
            assert diag.get('diagnostic_errors')
        else:
            assert diag['final_failure']['issues'][0]['path'] == expected_path
