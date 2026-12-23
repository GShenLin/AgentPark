"""Regression tests for interval-aligned stillness evidence and non-stuck state separation."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor import FastActorConfig, vision_client
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.motion_evidence import MovementSample
from src.computer_use.realtime.policy import Signal, Tuning
from src.providers.curl_types import CurlResponse
from tests.test_computer_use_cooperation import shared_writer
from tests.test_computer_use_live_cadence import scheduler_fixture


def _textured_jpeg_b64(shift_x: int = 0, shift_y: int = 0, *, seed: int = 11,
                       width: int = 192, height: int = 108) -> str:
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
    if shift_x or shift_y:
        base = np.roll(np.roll(base, shift_y, axis=0), shift_x, axis=1)
    ok, encoded = cv2.imencode('.jpg', base, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    return base64.b64encode(encoded).decode('ascii')


def _push(writer, ts: float, seq: int, *, gen: int, stuck: bool = False,
          sector_flow: tuple[float, float, float] | None = None,
          motion_sample: MovementSample | None = None, delay: float = 0.0):
    original = writer.clock
    writer.clock = lambda: ts + delay
    match = DriveMatch(
        score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None,
        stuck=stuck, sector_flow_px=sector_flow, motion_sample=motion_sample,
    )
    signal = Signal(
        revision=1, seq=seq, captured=ts, arrived=ts + delay, since=1.0, streak=2,
        match=match, controls=(),
    )
    try:
        writer.tick(signal, 1, Tuning(), lambda: False)
    finally:
        writer.clock = original


def _run_stall(writer, history, gen: int, drive: Drive, t0: float, s0: int,
               t_stop: float, s_stop: int, t_rev: float, s_rev: int, *,
               flow: tuple[float, float, float] | None = None,
               motion_sample: MovementSample | None = None):
    writer.pending = (gen, drive)
    _push(writer, t0, s0, gen=gen)
    _push(writer, t_stop, s_stop, gen=gen, stuck=True, sector_flow=flow, motion_sample=motion_sample)
    _push(writer, t_rev, s_rev, gen=gen, stuck=False)
    st, frame = writer.review_snapshot(t_rev), NS(seq=s_rev, captured=t_rev)
    obs = history.observe(frame, st, None, [])
    return frame, st, obs


def _extract_json_after(text: str, marker: str):
    start = text.index(marker) + len(marker)
    return json.loads(text[start:text.index('].', start) + 1])


def _extract_live_controls(text: str) -> dict:
    marker = ', live controls: '
    start = text.index(marker) + len(marker)
    return json.loads(text[start:text.index('. Past actual inputs ', start)])


def test_consecutive_same_view_stalls_retain_all_failed_actions_and_distinguish_moving_counterexample():
    """Reproduce r174 pattern: moving stops (p17-18) vs 5 consecutive stalled stops (p20-24) and reflex escape."""
    imgs = {
        2001: _textured_jpeg_b64(0, 0), 2121: _textured_jpeg_b64(24, 0), 2259: _textured_jpeg_b64(48, 0),
        2371: _textured_jpeg_b64(64, 0), 2479: _textured_jpeg_b64(64, 0), 2587: _textured_jpeg_b64(64, 0),
        2684: _textured_jpeg_b64(64, 0), 2786: _textured_jpeg_b64(64, 0), 2925: _textured_jpeg_b64(70, -4),
        3052: _textured_jpeg_b64(110, 0),
    }
    view = NS(live_image=lambda frame: ('Gameplay viewport 192x108 px, local origin (0,0)', 'image/jpeg', imgs[frame.seq]))
    history = ObservationHistory(view)
    writer, _, _ = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    history.observe(NS(seq=2001, captured=35.0), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])

    # Counterexamples p17-18: stillness stopped, but background visibly displaced.
    f18, st18, _ = _run_stall(
        writer, history, 17, Drive(view='pan', keys=['s'], travel=True),
        36.0, 2068, 36.63, 2105, 36.85, 2121,
        flow=(1.25, 1.22, 0.48), motion_sample=MovementSample(600, 40, 5.2, 9.4),
    )
    recs18 = _extract_json_after(history.describe(f18, st18, [1100]), 'and player actions): ')
    assert recs18[0]['policy'] == 17 and recs18[0]['keys'] == ['s']
    assert recs18[0]['sector_flow_px'] == [1.25, 1.22, 0.48] and recs18[0]['feature_motion_px'] == 5.2
    assert recs18[0]['frame_diff_gt8'] > 0.5

    _run_stall(
        writer, history, 18, Drive(view='pan', keys=['s'], travel=True),
        38.0, 2210, 38.86, 2258, 38.90, 2259,
        flow=(1.10, 1.19, 0.56), motion_sample=MovementSample(580, 48, 4.79, 8.6),
    )
    _run_stall(
        writer, history, 19, Drive(view='pan', keys=['s'], travel=True),
        40.0, 2343, 40.48, 2370, 40.50, 2371, flow=(0.04, 0.03, 0.03),
    )

    # p20 (travel=False, keys_ms=1800) through p23: 4 consecutive zero-displacement stalls.
    last_f = last_st = None
    for gen, drive, t0, s0, t_stop, s_stop, t_rev, s_rev, flow in (
        (20, Drive(view='pan', keys=['s'], travel=False, keys_ms=1800), 42.0, 2452, 42.47, 2478, 42.50, 2479, (0.02, 0.02, 0.02)),
        (21, Drive(view='pan', keys=['s', 'd'], travel=True, keys_ms=700), 44.0, 2559, 44.48, 2586, 44.50, 2587, (0.02, 0.02, 0.02)),
        (22, Drive(view='pan', keys=['s'], travel=True), 46.0, 2658, 46.47, 2683, 46.50, 2684, (0.02, 0.03, 0.03)),
        (23, Drive(view='pan', keys=['s'], travel=True, keys_ms=1800), 48.0, 2761, 48.48, 2785, 48.50, 2786, (0.03, 0.03, 0.03)),
    ):
        last_f, last_st, obs = _run_stall(writer, history, gen, drive, t0, s0, t_stop, s_stop, t_rev, s_rev, flow=flow)
        if gen == 20:
            assert last_st['travel'] == 'stopped_on_stillness'
        assert len(obs.images) == 2 and obs.images[0][0].startswith('Previous frame ')

    desc24 = history.describe(last_f, last_st, [1340])
    assert 'stillness_updates' not in desc24 and 'Intervals after latest stillness:' not in desc24
    by_p = {r['policy']: r for r in _extract_json_after(desc24, 'and player actions): ')}
    assert by_p[20]['interval'] == '2371->2479' and by_p[20]['keys'] == ['s'] and by_p[20]['frame_diff_gt8'] == 0.0
    assert by_p[21]['interval'] == '2479->2587' and by_p[21]['keys'] == ['d', 's'] and by_p[21]['frame_diff_gt8'] == 0.0
    assert by_p[22]['interval'] == '2587->2684' and by_p[22]['keys'] == ['s'] and by_p[22]['frame_diff_gt8'] == 0.0
    assert by_p[23]['interval'] == '2684->2786' and by_p[23]['keys'] == ['s'] and by_p[23]['sector_flow_px'] == [0.03, 0.03, 0.03]
    assert by_p[18]['feature_motion_px'] == 4.79 and by_p[18]['frame_diff_gt8'] > 0.5

    # Policy 24: s+d stalls at f2891 -> reflex:stillness presses w and begins escaping!
    f25, st25, obs25 = _run_stall(
        writer, history, 24,
        Drive(view='pan', keys=['s', 'd'], travel=True, on_stillness=dict(steps=[dict(control='w', duration_ms=650)])),
        50.0, 2864, 50.48, 2891, 50.85, 2925, flow=(0.02, 0.02, 0.02),
    )
    assert len(obs25.images) == 2
    desc25 = history.describe(f25, st25, [1300])
    live25 = _extract_live_controls(desc25)
    assert live25['held'] == ['w'] and live25['active_reaction']['reason'] == 'stillness'
    assert live25['last_stillness']['keys'] == ['d', 's'] and live25['last_stillness']['control'] == 'w'
    p24_rec = [r for r in _extract_json_after(desc25, 'and player actions): ') if r['policy'] == 24][0]
    assert p24_rec['keys'] == ['d', 's'] and p24_rec['reflex'] == 'w' and p24_rec['reflex_presses'] == {'w': 1}
    assert p24_rec['state'] == 'active' and p24_rec['frame_diff_gt8'] > 0.5

    # Policy 25: reflex finishes, camera turns right (no stillness in 2925->3052).
    _push(writer, 51.30, 2960, gen=24, stuck=False)
    writer.pending = (25, Drive(view='pan', keys=[], yaw=1200, pan_ms=500))
    for i in range(12):
        _push(writer, 51.40 + i * 0.04, 2970 + i * 5, gen=25, stuck=False)
    _push(writer, 52.00, 3052, gen=25, stuck=False)
    st26, f26 = writer.review_snapshot(52.00), NS(seq=3052, captured=52.00)
    history.observe(f26, st26, None, [])
    desc26 = history.describe(f26, st26, [1200])
    live26 = _extract_live_controls(desc26)
    assert 'last_stillness' not in live26 and 'travel' not in live26
    recs26 = [r for r in _extract_json_after(desc26, 'and player actions): ') if r['policy'] == 24]
    assert len(recs26) == 1 and recs26[0]['state'] == 'finished' and recs26[0]['reflex_presses'] == {'w': 1}
    post26 = _extract_json_after(desc26, 'Intervals after latest stillness: ')
    assert len(post26) == 1 and post26[0]['interval'] == '2925->3052'
    assert 'camera_turned' in post26[0]['status'] and post26[0]['dx'] > 0


def test_non_stuck_states_and_stale_stillness_guards():
    """Distinguish moved, camera turn, active detour, no-dispatch/maintain/withheld/interrupted, and player."""
    view = NS(live_image=lambda frame: ('view', 'image/jpeg', _textured_jpeg_b64(frame.seq % 40, 0)))
    history = ObservationHistory(view)
    writer, _, _ = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    history.observe(NS(seq=100, captured=1.0), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])

    f1, st1, _ = _run_stall(writer, history, 1, Drive(view='pan', keys=['w'], travel=True),
                            1.10, 110, 1.60, 160, 1.65, 165, flow=(0.01, 0.02, 0.01))
    assert _extract_live_controls(history.describe(f1, st1, []))['last_stillness']['frame'] == 160

    # 1) kind='maintain' on same policy with no new dispatched input drops stale last_stillness.
    _push(writer, 2.00, 200, gen=1, stuck=False)
    st2, f2 = writer.review_snapshot(2.00), NS(seq=200, captured=2.00)
    history.observe(f2, st2, None, [])
    desc2 = history.describe(f2, st2, [])
    assert 'last_stillness' not in _extract_live_controls(desc2)
    assert _extract_json_after(desc2, 'Intervals after latest stillness: ')[-1]['status'] == ['no_reported_actor_input']

    # 2) Policy 2 moves freely without stillness (with feature_motion).
    writer.pending = (2, Drive(view='pan', keys=['a'], travel=True))
    _push(writer, 2.10, 210, gen=2)
    _push(writer, 2.70, 270, gen=2, stuck=False, motion_sample=MovementSample(550, 50, 6.4, 9.2))
    st3, f3 = writer.review_snapshot(2.70), NS(seq=270, captured=2.70)
    history.observe(f3, st3, None, [])
    desc3 = history.describe(f3, st3, [])
    assert 'last_stillness' not in _extract_live_controls(desc3)
    post3 = _extract_json_after(desc3, 'Intervals after latest stillness: ')[-1]
    assert post3['interval'] == '200->270' and post3['status'] == ['no_stillness'] and post3['feature_motion_px'] == 6.4

    # 3) Focus loss interruption -> explicit interrupted status.
    writer.suspend(2.85)
    st4, f4 = writer.review_snapshot(2.90), NS(seq=290, captured=2.90)
    history.observe(f4, st4, None, [])
    post4 = _extract_json_after(history.describe(f4, st4, []), 'Intervals after latest stillness: ')[-1]
    assert 'interrupted:input_unavailable' in post4['status']

    # 4) Manual synthetic state with stale last_stillness (frame <= prev_seq) + player/withheld is never re-counted.
    stale_state = dict(
        view='pan', held=[], dispatched=[], relative_counts=(0, 0),
        last_stillness=dict(frame=160, policy=1, keys=['w'], state='stopped', presses={}, held_ms=500),
        withheld=dict(columns=['at_ms', 'control', 'reason'], events=[(3000, 'w', 'player_overlap')], incomplete=False),
        player_assisted=True,
    )
    f5 = NS(seq=320, captured=3.20)
    history.observe(f5, stale_state, None, [])
    desc5 = history.describe(f5, stale_state, [])
    assert 'last_stillness' not in _extract_live_controls(desc5)
    assert len(_extract_json_after(desc5, 'and player actions): ')) == 1
    post5 = _extract_json_after(desc5, 'Intervals after latest stillness: ')[-1]
    assert {'player_assisted', 'withheld', 'no_reported_actor_input'}.issubset(set(post5['status']))

    # 5) Rolling window eviction after 6 non-stillness intervals removes old stillness completely.
    for k in range(6):
        st = dict(view='pan', held=[], dispatched=['w'], relative_counts=(0, 0))
        history.observe(NS(seq=400 + k * 20, captured=4.0 + k * 0.5), st, None, [])
    desc_clean = history.describe(NS(seq=500, captured=6.5), dict(view='pan', held=[], dispatched=['w'], relative_counts=(0, 0)), [])
    assert 'Recent stillness' not in desc_clean and 'Intervals after latest stillness' not in desc_clean


def test_player_overlap_during_stillness_marks_player_assisted_and_yielded_without_crediting_press():
    """Cooperative play: player overlap during stillness detour is flagged and never credited as dispatched."""
    writer, _, tick, player = shared_writer()
    history = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', _textured_jpeg_b64(0, 0))))
    history.observe(NS(seq=900, captured=0.9), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True, on_stillness=dict(steps=[dict(control='d', duration_ms=240)]))
    tick(1.0)
    player.add('a')
    _push(writer, 1.58, 1580, gen=1, stuck=True, sector_flow=(0.02, 0.02, 0.02))
    tick(2.1)
    st, f = writer.review_snapshot(2.1), NS(seq=2100, captured=2.1)
    history.observe(f, st, None, [])
    recs = _extract_json_after(history.describe(f, st, []), 'and player actions): ')
    assert len(recs) == 1 and recs[0]['keys'] == ['w'] and recs[0]['reflex'] == 'd'
    assert 'reflex_presses' not in recs[0] and recs[0]['yielded'] == {'d': 'player_overlap'}
    assert recs[0]['player_assisted'] is True


def test_stillness_yaw_and_pre_review_supersede_preserved_accurately():
    """Stillness yaw records turn counts; superseded stillness before review is delivered once without leaking."""
    writer, _, _ = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    history = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', _textured_jpeg_b64(frame.seq % 50, 0))))
    history.observe(NS(seq=900, captured=0.9), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])

    writer.pending = (1, Drive(
        view='pan', keys=['w'], travel=True,
        on_stillness=dict(steps=[dict(control='s', duration_ms=300)]), stillness_yaw=1400,
    ))
    _push(writer, 1.0, 1000, gen=1)
    _push(writer, 1.6, 1600, gen=1, stuck=True, sector_flow=(0.05, 0.04, 0.8))
    writer.pending = (2, Drive(view='pan', keys=['a'], travel=True))
    _push(writer, 1.68, 1680, gen=2, stuck=False)

    st, f = writer.review_snapshot(1.68), NS(seq=1680, captured=1.68)
    assert 'last_stillness' not in st and len(st['stillness_updates']) == 1
    assert st['stillness_updates'][0]['state'] == 'superseded'
    history.observe(f, st, None, [])
    desc = history.describe(f, st, [])
    assert 'last_stillness' not in _extract_live_controls(desc)
    recs = _extract_json_after(desc, 'and player actions): ')
    assert recs[0]['policy'] == 1 and recs[0]['keys'] == ['w']
    assert recs[0]['stillness_yaw'] == 1400 and recs[0]['state'] == 'superseded'

    _push(writer, 1.90, 1900, gen=2, stuck=False)
    st_next = writer.review_snapshot(1.90)
    assert st_next['stillness_updates'] == [] and 'last_stillness' not in st_next


def test_production_responses_and_chat_payloads_carry_correlated_stillness_evidence(monkeypatch):
    """Verify exact HTTP JSON payloads sent to OpenAI Responses and Chat Completions APIs."""
    imgs = {100: _textured_jpeg_b64(0, 0), 200: _textured_jpeg_b64(0, 0), 300: _textured_jpeg_b64(0, 0), 400: _textured_jpeg_b64(36, 0)}
    view = NS(live_image=lambda frame: ('Gameplay viewport 192x108 px, local origin (0,0)', 'image/jpeg', imgs[frame.seq]))
    history = ObservationHistory(view)
    writer, _, _ = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    history.observe(NS(seq=100, captured=1.0), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])

    _run_stall(writer, history, 1, Drive(view='pan', keys=['s'], travel=True), 1.1, 110, 1.6, 199, 1.65, 200, flow=(0.02, 0.02, 0.02))
    f2, st2, obs2 = _run_stall(writer, history, 2, Drive(view='pan', keys=['s', 'd'], travel=True), 2.0, 210, 2.5, 299, 2.55, 300, flow=(0.02, 0.03, 0.02))
    prompt2 = history.describe(f2, st2, [420])

    writer.pending = (3, Drive(view='pan', keys=[], yaw=1000, pan_ms=450))
    for i in range(10):
        _push(writer, 3.0 + i * 0.04, 310 + i * 5, gen=3, stuck=False)
    _push(writer, 3.6, 400, gen=3, stuck=False)
    st3, f3 = writer.review_snapshot(3.6), NS(seq=400, captured=3.6)
    obs3 = history.observe(f3, st3, None, [])
    prompt3 = history.describe(f3, st3, [400])

    sent_responses, sent_chat = [], []
    sse_body = 'data: ' + json.dumps({
        'type': 'response.completed',
        'response': {'status': 'completed', 'output': [{
            'type': 'function_call', 'name': 'live_game', 'status': 'completed',
            'arguments': json.dumps(dict(kind='drive', summary='turn to clear', drive=dict(view='pan', keys=[]))),
        }]},
    }) + '\n\n'
    client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False))
    monkeypatch.setattr(client, '_load_provider_config', lambda: {'provider': 'openai', 'apiKey': 'test'})
    monkeypatch.setattr(
        vision_client, 'resolve_provider_request_credentials',
        lambda _cfg: NS(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    monkeypatch.setattr(client._transport, 'request', lambda **kw: (sent_responses.append(json.loads(kw['body'].decode('utf-8'))), CurlResponse(body=sse_body, status_code=200))[1])
    client.decide_live(prompt_text=prompt2, images=obs2.images, controls=['move_relative', 's', 'd'], cancel=None)
    resp_text = sent_responses[0]['input'][0]['content'][0]['text']
    assert 'stillness_updates' not in resp_text
    assert [(r['interval'], r['keys'], r['frame_diff_gt8']) for r in _extract_json_after(resp_text, 'and player actions): ')] == [
        ('100->200', ['s'], 0.0), ('200->300', ['d', 's'], 0.0),
    ]
    assert sent_responses[0]['input'][0]['content'][1]['text'].startswith('Previous frame 200 ')
    assert sent_responses[0]['input'][0]['content'][3]['text'].startswith('Current frame 300 (current):')

    chat_body = json.dumps({'choices': [{'message': {'tool_calls': [{'type': 'function', 'function': {
        'name': 'live_game',
        'arguments': json.dumps(dict(kind='drive', summary='advance new heading', drive=dict(view='pan', keys=[]))),
    }}]}}]})
    chat_client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False))
    monkeypatch.setattr(chat_client, '_load_provider_config', lambda: {'provider': 'openai_chat', 'apiStyle': 'chat_completions', 'apiKey': 'test'})
    monkeypatch.setattr(chat_client._transport, 'request', lambda **kw: (sent_chat.append(json.loads(kw['body'].decode('utf-8'))), CurlResponse(body=chat_body, status_code=200))[1])
    chat_client.decide_live(prompt_text=prompt3, images=obs3.images, controls=['move_relative', 's', 'd'], cancel=None)
    chat_text = sent_chat[0]['messages'][1]['content'][0]['text']
    assert 'last_stillness' not in _extract_live_controls(chat_text) and 'stillness_updates' not in chat_text
    chat_post = _extract_json_after(chat_text, 'Intervals after latest stillness: ')
    assert chat_post[0]['interval'] == '300->400' and 'camera_turned' in chat_post[0]['status']
