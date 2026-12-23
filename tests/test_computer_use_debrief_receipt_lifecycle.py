"""Offline regression tests for debrief lifecycle, publish isolation, multi-pass, and cancellation."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS
from unittest.mock import patch

from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.contracts import Debrief
from src.computer_use.fast_actor.learning.review import Assessment
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlTransportError
from src.runtime_cancellation import CancellationRequested
from tests.debrief_receipt_test_helpers import (
    CANARY,
    PRIOR_PROGRESS_PLACE,
    SECRET_KEY,
    TOOL,
    build_campaign,
    chat_tool_response,
    make_debrief,
    make_loss_clip,
    run_with_transport,
)


@pytest.mark.parametrize(('mode', 'expected_stop', 'expected_status', 'expected_stage'), [
    ('save', 'review_failed', 'failed', 'save_strategy'),
    ('publish_cancel', 'review_cancelled', 'cancelled', 'publish_cancel_check'),
    ('publish_expire', 'review_expired', 'expired', 'publish_cancel_check'),
    ('admission', 'review_failed', 'failed', 'publish_admission'),
])
def test_publish_failures_strip_uncommitted_body_preserve_generated_flag_and_prior_progress(
    tmp_path, mode, expected_stop, expected_status, expected_stage,
):
    def save_hook(_rev, strat, _saves):
        if mode == 'save' and strat.number == 175:
            raise OSError(f'disk full at C:/secret/{CANARY}/profile.json')

    def publish_hook(camp, _row, _state, report):
        if mode == 'publish_cancel':
            camp.cancel.set()
        elif mode == 'publish_expire':
            camp.review_cancel.deadline = 0.0
        elif mode == 'admission':
            report['debrief'][SECRET_KEY] = CANARY

    c, brief, detail, saves, n, restored = run_with_transport(
        tmp_path / mode,
        lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief(evidence=SECRET_KEY, tactic=CANARY)),
        save_hook=save_hook,
        publish_hook=publish_hook,
    )
    assert n == 1 and c.stop == expected_stop and saves == [174] and restored.number == 174
    assert PRIOR_PROGRESS_PLACE in restored.places
    row, brow = detail['learning']['rounds'][-1], brief['learning']['rounds'][-1]
    assert row['review_state']['status'] == expected_status
    assert row['review_state']['committed'] is False and row['review_state']['generated'] is True
    assert row['review_state']['stage'] == expected_stage
    assert 'review' not in row and 'uncommitted_review' not in row
    assert 'uncommitted_review' not in brow
    assert CANARY not in json.dumps(detail) and SECRET_KEY not in json.dumps(detail)
    assert CANARY not in json.dumps(brief) and SECRET_KEY not in json.dumps(brief)


def test_cancellation_double_escape_and_expiry_stay_distinct_from_review_failed(tmp_path):
    def cancel_on_retry(idx, _kw, camp):
        if idx == 0:
            return chat_tool_response(TOOL, make_debrief(evidence='x' * 321))
        camp.cancel.set()
        raise CancellationRequested('cancelled')

    c_can, brief_c, detail_c, saves_c, n_c, rest_c = run_with_transport(tmp_path / 'cancel', cancel_on_retry)
    assert n_c == 2 and c_can.stop == 'review_cancelled' and saves_c == [174] and rest_c.number == 174
    row_c = detail_c['learning']['rounds'][-1]
    assert row_c['review_state']['status'] == 'cancelled' and row_c['review_state']['interruption'] == 'review_cancelled'
    assert row_c['review_state']['committed'] is False and row_c['review_state']['attempts'] == 2
    assert 'error' not in row_c and 'attempt_errors' not in json.dumps(brief_c)
    assert row_c['review_diagnostics']['calls'][0]['attempt_errors'][0]['stage'] == 'schema_validation'

    def expire_on_first(_idx, _kw, camp):
        camp.review_cancel.deadline = 0.0
        raise CancellationRequested('expired')

    c_exp, _, detail_e, saves_e, _, rest_e = run_with_transport(tmp_path / 'expired', expire_on_first)
    assert c_exp.stop == 'review_expired' and saves_e == [174] and rest_e.number == 174
    assert detail_e['learning']['rounds'][-1]['review_state']['status'] == 'expired'
    assert 'error' not in detail_e['learning']['rounds'][-1]

    def double_esc(_idx, _kw, camp):
        camp.run.token.reason = 'double_escape'
        camp.run.token.is_triggered = True
        raise CancellationRequested('double_escape')

    c_esc, _, detail_d, saves_d, _, rest_d = run_with_transport(tmp_path / 'double_esc', double_esc)
    assert c_esc.stop == 'double_escape' and saves_d == [174] and rest_d.number == 174
    assert detail_d['learning']['rounds'][-1]['review_state']['status'] == 'cancelled'
    assert detail_d['learning']['rounds'][-1]['review_state']['interruption'] == 'double_escape'


def test_second_pass_attribution_isolates_unobserved_clean_shrink_and_meter_calls(tmp_path):
    # A) Pass 1 repaired, pass 2 unobserved stub commits -> final state does NOT inherit pass 1 counts/repaired.
    def meter_unobserved(self_strat, old_clip, cl, cancel):
        self_strat.meter = NS(name='hp')
        cl.structured_review = lambda *a, **kw: Assessment.model_validate(make_debrief())
        return make_loss_clip(old_clip), {'status': 'calibrated'}

    c_u, _, detail_u, saves_u, n_u, rest_u = run_with_transport(
        tmp_path / 'second_unobserved',
        lambda i, _kw, _c: chat_tool_response(TOOL, make_debrief(evidence='a' * 321 if i == 0 else 'ok')),
        has_resource=False,
        extra_patches=(patch.object(Strategy, 'study_meter', meter_unobserved),),
    )
    assert n_u == 2 and c_u.stop == 'round_budget' and saves_u == [174, 175] and rest_u.number == 175
    st_u = detail_u['learning']['rounds'][-1]['review_state']
    assert st_u['committed'] is True and st_u['debrief_pass'] == 2
    assert not any(k in st_u for k in ('attempts', 'retries', 'repaired', 'transport_retry'))
    assert detail_u['learning']['rounds'][-1]['review_diagnostics']['calls'][0]['outcome'] == 'repaired'

    # B) Pass 1 shrinks 18->10, pass 2 succeeds cleanly on first try -> pass 2 is NOT marked repaired/transport_retry.
    def meter_real(self_strat, old_clip, cl, cancel):
        self_strat.meter = NS(name='hp')
        return make_loss_clip(old_clip), {'status': 'calibrated'}

    def pass1_shrink_pass2_clean(i, _kw, _c):
        if i == 0:
            raise CurlTransportError(CANARY, curl_exit_code=28)
        return chat_tool_response(TOOL, make_debrief())

    c_cl, _, detail_cl, saves_cl, n_cl, rest_cl = run_with_transport(
        tmp_path / 'second_clean', pass1_shrink_pass2_clean, has_resource=False,
        extra_patches=(patch.object(Strategy, 'study_meter', meter_real),),
    )
    assert n_cl == 3 and c_cl.stop == 'round_budget' and saves_cl == [174, 175] and rest_cl.number == 175
    st_cl = detail_cl['learning']['rounds'][-1]['review_state']
    assert st_cl['debrief_pass'] == 2 and st_cl['attempts'] == 1 and st_cl['retries'] == 0
    assert st_cl['total_debrief_calls'] == 3
    assert 'repaired' not in st_cl and 'transport_retry' not in st_cl
    assert len(detail_cl['learning']['rounds'][-1]['review_diagnostics']['calls']) == 3

    # C) Pass 1 succeeds cleanly, pass 2 shrinks 18->10 -> pass 2 IS marked repaired & transport_retry.
    def pass1_clean_pass2_shrink(i, _kw, _c):
        if i == 1:
            raise CurlTransportError(CANARY, curl_exit_code=28)
        return chat_tool_response(TOOL, make_debrief())

    c_sh, _, detail_sh, saves_sh, n_sh, rest_sh = run_with_transport(
        tmp_path / 'second_shrink', pass1_clean_pass2_shrink, has_resource=False,
        extra_patches=(patch.object(Strategy, 'study_meter', meter_real),),
    )
    assert n_sh == 3 and c_sh.stop == 'round_budget' and saves_sh == [174, 175] and rest_sh.number == 175
    st_sh = detail_sh['learning']['rounds'][-1]['review_state']
    assert st_sh['debrief_pass'] == 2 and st_sh['attempts'] == 1 and st_sh['retries'] == 0
    assert st_sh['repaired'] is True and st_sh['transport_retry'] is True
    assert len(detail_sh['learning']['rounds'][-1]['review_diagnostics']['calls']) == 3

    # D) identify_meter failure & independent repair never contaminate debrief_episode.
    def meter_fails(idx, _kw, _c):
        return chat_tool_response(TOOL, make_debrief()) if idx == 0 else chat_tool_response('identify_meter', {'evidence': 'bar', 'player_bar': None, SECRET_KEY: 1})

    c_m, brief_m, detail_m, saves_m, n_m, rest_m = run_with_transport(tmp_path / 'meter_fail', meter_fails, has_resource=False)
    assert n_m == 5 and c_m.stop == 'review_failed' and saves_m == [174] and rest_m.number == 174
    assert detail_m['learning']['rounds'][-1]['review_state']['stage'] == 'meter_identification'
    assert detail_m['learning']['rounds'][-1]['error'].startswith('identify_meter failed')
    assert SECRET_KEY not in json.dumps(detail_m) and SECRET_KEY not in json.dumps(brief_m)


def test_study_read_and_client_close_failures_distinguish_commit_and_preserve_primary_error(tmp_path):
    c_st, brief_st, detail_st, saves_st, n_st, rest_st = run_with_transport(
        tmp_path / 'study_fail',
        lambda _i, _kw, _c: chat_tool_response(CANARY, {'labels': []}),
        study_pages={100: ('Controls page', 'image/jpeg', 'AAAA')},
    )
    assert n_st == 4 and c_st.stop == 'review_failed' and saves_st == [174] and rest_st.number == 174
    assert detail_st['learning']['rounds'][-1]['review_state']['stage'] == 'study_read'
    assert CANARY not in json.dumps(detail_st) and CANARY not in json.dumps(brief_st)

    # client.close() failure AFTER commit keeps status='committed' and close_failed=True.
    c_cl, brief_cl, detail_cl, saves_cl, _, rest_cl = run_with_transport(
        tmp_path / 'close_after_commit',
        lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief()),
        close_exc=RuntimeError(f'close leak {SECRET_KEY}'),
    )
    assert c_cl.stop == 'review_failed' and saves_cl == [174, 175] and rest_cl.number == 175
    row_cl = detail_cl['learning']['rounds'][-1]
    assert row_cl['review_state']['status'] == 'committed' and row_cl['review_state']['close_failed'] is True
    assert 'review' in row_cl and row_cl['review_diagnostics']['outcome'] == 'close_failed'
    assert SECRET_KEY not in json.dumps(detail_cl) and SECRET_KEY not in json.dumps(brief_cl)

    # client.close() failure AFTER debrief failure preserves primary ValidationError + records client_close_error.
    c_b, brief_b, detail_b, saves_b, _, rest_b = run_with_transport(
        tmp_path / 'close_after_fail',
        lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief(evidence='x' * 321)),
        close_exc=RuntimeError(f'secondary close {SECRET_KEY}'),
    )
    assert c_b.stop == 'review_failed' and saves_b == [174] and rest_b.number == 174
    row_b = detail_b['learning']['rounds'][-1]
    assert row_b['review_state']['stage'] == 'debrief_review' and row_b['review_state']['error_type'] == 'ValidationError'
    assert row_b['review_diagnostics']['client_close_error']['reason'] == 'client_close_failed'
    assert SECRET_KEY not in json.dumps(detail_b) and SECRET_KEY not in json.dumps(brief_b)


def test_memory_admission_rejection_and_cross_round_isolation_never_fabricate_attempts(tmp_path):
    c_adm, actor_adm, res_adm, saves_adm, _ = build_campaign()
    legacy = Debrief(
        outcome='defeat', evidence_frame=300, evidence='obs', hypothesis='hyp', uncertainty='u',
        encounters=[], change='chg', plan=dict(objective='o', tactic='t', verify='v', abandon_if='a'),
        designs=[], public_question=None, resume=True, terminal_evidence=None,
    )
    stub_assessment = NS(
        **legacy.model_dump(),
        renewal=NS(model_dump=lambda: dict(basis='new_tactic', replaces=None, difference='d')),
        strikes=[], false_alarms=[], counter_proposals=[],
    )
    with patch('src.computer_use.fast_actor.learning.strategy.review_episode', return_value=stub_assessment), \
            patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
        c_adm.complete(actor_adm, res_adm, {}, lambda: NS(close=lambda: None))
    assert c_adm.stop == 'review_failed' and saves_adm == [174]
    row_adm = c_adm.rounds[-1]
    assert row_adm['review_state']['stage'] == 'memory_admission' and row_adm['review_state']['committed'] is False
    assert 'attempts' not in row_adm['review_state'] and 'calls' not in row_adm['review_diagnostics']

    # Cross-round isolation on shared client: Round 1 repaired trace must not bleed into Round 2 unobserved failure.
    shared_client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    c2, actor2, res2, _saves2, _ = build_campaign(rounds_budget=2)
    r1_seq = [chat_tool_response(TOOL, make_debrief(evidence='x' * 321)), chat_tool_response(TOOL, make_debrief())]
    idx = 0

    def _r1_req(_t, **kw):
        nonlocal idx
        resp = r1_seq[idx]
        idx += 1
        return resp

    with patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
               return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch.object(CurlHttpTransport, 'request', _r1_req), \
            patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
        c2.complete(actor2, res2, {}, lambda: shared_client)
    assert shared_client.last_structured_review is not None and c2.rounds[0]['review_state']['repaired'] is True

    with pytest.raises(ValidationError) as exc_info:
        Assessment.model_validate({**make_debrief(), SECRET_KEY: 1})
    with patch('src.computer_use.fast_actor.learning.strategy.review_episode', side_effect=exc_info.value), \
            patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
        c2.complete(actor2, res2, {}, lambda: shared_client)
    row2 = c2.rounds[1]
    assert c2.stop == 'review_failed' and row2['review_state']['committed'] is False
    assert 'attempts' not in row2['review_state'] and 'calls' not in row2['review_diagnostics']
    assert SECRET_KEY not in json.dumps(row2) and 'attempts' not in row2['error']
