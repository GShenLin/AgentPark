"""Regression tests for short-step objective interval feedback, pixel-first sampling, and strict decode errors."""
from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor import FastActorConfig, vision_client
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.fast_actor.stillness_evidence import sample_small_gray
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.policy import Box
from src.providers.curl_types import CurlResponse


def _textured_bgr(shift_x: int = 0, shift_y: int = 0, *, seed: int = 23,
                  width: int = 192, height: int = 108) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
    if shift_x or shift_y:
        base = np.roll(np.roll(base, shift_y, axis=0), shift_x, axis=1)
    return base


def _encode_jpg_b64(bgr: np.ndarray) -> str:
    ok, encoded = cv2.imencode('.jpg', bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    return base64.b64encode(encoded).decode('ascii')


def _extract_interval_changes(text: str) -> list[dict]:
    marker = 'Recent interval changes ('
    start = text.index(marker)
    arr_start = text.index(': [', start) + 2
    arr_end = text.index('].', arr_start) + 1
    return json.loads(text[arr_start:arr_end])


def test_short_step_movement_without_stillness_surfaces_objective_interval_changes_and_hold_ms():
    """Short timed steps (keys_ms < 900, stuck=False, no stillness event) still expose objective frame diff."""
    imgs = {
        3900: _encode_jpg_b64(_textured_bgr(0, 0)),
        4017: _encode_jpg_b64(_textured_bgr(0, 0)),    # short 'w' with zero shift
        4135: _encode_jpg_b64(_textured_bgr(36, 0)),   # short 'd' displacement counterexample
        4512: _encode_jpg_b64(_textured_bgr(36, 0)),   # short 'w' with zero shift
        4756: _encode_jpg_b64(_textured_bgr(72, 0)),   # empty prev_dispatched gap (like P20/P35)
        4897: _encode_jpg_b64(_textured_bgr(72, 0)),   # short 'w' 653ms with zero shift (like P36)
    }
    history = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', imgs[frame.seq])))

    steps = [
        (3900, 70.0, ['a', 's'], None, (0, 0)),
        (4017, 72.1, ['w'], [('w', 0, 442)], (0, 0)),
        (4135, 74.1, ['d'], [('d', 0, 548)], (0, 0)),
        (4512, 76.2, ['w'], [('w', 0, 528)], (0, 0)),
        (4756, 80.5, [], None, (0, 0)),
        (4897, 82.9, ['w'], [('w', 0, 653)], (0, 0)),
    ]
    last_frame = last_state = None
    for seq, ts, dispatched, move_ms, rel in steps:
        st = dict(view='pan', held=[], dispatched=dispatched, relative_counts=rel, stuck=False)
        if move_ms is not None:
            st['movement_ms'] = move_ms
        f = NS(seq=seq, captured=ts)
        history.observe(f, st, None, [])
        last_frame, last_state = f, st

    desc = history.describe(last_frame, last_state, [950])
    assert 'Recent stillness' not in desc
    assert 'not a pass/blocked verdict' in desc
    assert 'empty controls only means none reported in that snapshot' in desc
    assert 'no_input_dispatched' not in desc
    rows = _extract_interval_changes(desc)
    assert [r['interval'] for r in rows] == [
        '3900->4017', '4017->4135', '4135->4512', '4512->4756', '4756->4897',
    ]
    assert rows[0]['controls'] == ['w'] and rows[0]['move_ms'] == {'w': 442} and rows[0]['frame_diff_gt8'] == 0.0
    assert rows[1]['controls'] == ['d'] and rows[1]['move_ms'] == {'d': 548} and rows[1]['frame_diff_gt8'] > 0.5
    # Empty-dispatched gap (P20/P35 pattern) is preserved honestly without fabricating "nothing sent".
    assert rows[3]['controls'] == [] and rows[3]['frame_diff_gt8'] > 0.5 and 'move_ms' not in rows[3]
    assert rows[4]['controls'] == ['w'] and rows[4]['move_ms'] == {'w': 653} and rows[4]['frame_diff_gt8'] == 0.0


def test_pure_turn_idle_and_combat_measuring_omit_interval_changes_and_preserve_uncertainty_flags(monkeypatch):
    """Pure turns, idle frames, and combat measuring stay quiet; player/withheld/interrupted flags are preserved."""
    imgs = {i: _encode_jpg_b64(_textured_bgr(i * 10, 0)) for i in range(1, 7)}
    history = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', imgs[frame.seq])))

    # Idle + pure camera turn -> no non-camera actor action, so no Recent interval changes noise.
    history.observe(NS(seq=1, captured=1.0), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])
    st_turn = dict(view='pan', held=[], dispatched=['move_relative'], relative_counts=(240, 0))
    history.observe(NS(seq=2, captured=2.0), st_turn, None, [])
    assert 'Recent interval changes' not in history.describe(NS(seq=2, captured=2.0), st_turn, [])

    # Active combat measuring without stillness skips image decoding and omits Recent interval changes.
    decode_calls = []
    real_imdecode = cv2.imdecode
    monkeypatch.setattr(cv2, 'imdecode', lambda *a, **kw: (decode_calls.append(1), real_imdecode(*a, **kw))[1])
    st_combat = dict(
        view='pan', held=[], dispatched=['w'], relative_counts=(0, 0),
        gauge_triggered=True, lowest_verified_fill=0.82,
    )
    history.observe(NS(seq=3, captured=3.0), st_combat, None, [])
    assert decode_calls == []
    assert 'Recent interval changes' not in history.describe(NS(seq=3, captured=3.0), st_combat, [])

    # Non-measuring action with player_assisted + withheld + interrupted preserves every uncertainty flag.
    history.observe(NS(seq=4, captured=4.0), dict(view='pan', held=[], dispatched=['w'], relative_counts=(0, 0)), None, [])
    st_mixed = dict(
        view='pan', held=[], dispatched=['w'], relative_counts=(0, 0),
        player_assisted=True,
        withheld=dict(columns=['at_ms', 'control', 'reason'], events=[(4500, 'd', 'player_overlap')], incomplete=False),
        interrupted_policy=dict(policy=4, reason='input_unavailable', presses={'w': 1}, released=['w'], no_new_press=[]),
    )
    history.observe(NS(seq=5, captured=5.0), st_mixed, None, [])
    rows = _extract_interval_changes(history.describe(NS(seq=5, captured=5.0), st_mixed, []))
    assert rows[-1]['player_assisted'] is True
    assert rows[-1]['withheld'] is True
    assert rows[-1]['interrupted'] == 'input_unavailable'


def test_raw_frame_pixels_avoid_jpeg_decode_single_decode_per_turn_and_corrupt_image_raises(monkeypatch):
    """Production frame.pixels skips JPEG decode; encoded fallback decodes at most 1 image and never swallows errors."""
    # 1) Production Frame.pixels path: 0 cv2.imdecode calls even when view returns placeholder base64.
    decode_calls = []
    real_imdecode = cv2.imdecode
    monkeypatch.setattr(cv2, 'imdecode', lambda *a, **kw: (decode_calls.append(1), real_imdecode(*a, **kw))[1])

    pix_a = _textured_bgr(0, 0, width=160, height=90)
    pix_b = pix_a.copy()
    # Change only outside the authorized viewport crop (x < 20): viewport diff must still be 0.0!
    pix_b[:, :20] = 255 - pix_b[:, :20]
    pix_c = _textured_bgr(25, 0, width=160, height=90)

    view = NS(
        size=(160, 90),
        rect=(0, 0, 160, 90),
        scope=NS(area=Box(x=20, y=10, width=120, height=70)),
        live_image=lambda frame: (f'f{frame.seq}', 'image/jpeg', 'AAAA'),
    )
    history = ObservationHistory(view)
    history.observe(Frame(1, 1.0, 1.0, pix_a), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])
    st2 = dict(view='pan', held=[], dispatched=['w'], relative_counts=(0, 0))
    history.observe(Frame(2, 2.0, 2.0, pix_b), st2, None, [])
    st3 = dict(view='pan', held=[], dispatched=['d'], relative_counts=(0, 0))
    history.observe(Frame(3, 3.0, 3.0, pix_c), st3, None, [])
    assert decode_calls == []
    rows = _extract_interval_changes(history.describe(Frame(3, 3.0, 3.0, pix_c), st3, []))
    assert rows[0]['frame_diff_gt8'] == 0.0
    assert rows[1]['frame_diff_gt8'] > 0.5

    # 2) Encoded-image fallback (no frame.pixels) decodes at most 1 image per observe(), never sweep/motion/prev.
    b64_a = _encode_jpg_b64(_textured_bgr(0, 0))
    b64_b = _encode_jpg_b64(_textured_bgr(15, 0))
    b64_m = _encode_jpg_b64(_textured_bgr(7, 0))
    b64_s = _encode_jpg_b64(_textured_bgr(4, 0))
    enc_map = {10: b64_a, 11: b64_s, 12: b64_m, 13: b64_b}
    enc_history = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', enc_map[frame.seq])))
    enc_history.observe(NS(seq=10, captured=1.0), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])
    decode_calls.clear()
    enc_history.observe(
        NS(seq=13, captured=2.0),
        dict(view='pan', held=[], dispatched=['w'], relative_counts=(0, 0)),
        NS(seq=12, captured=1.6),
        [(80, NS(seq=11, captured=1.3))],
    )
    assert len(decode_calls) == 1

    # 3) Non-image placeholder returns None cleanly; corrupt image/* payloads raise loudly instead of returning None.
    assert sample_small_gray(NS(seq=1), ('view', '', 'screen')) is None
    with pytest.raises((ValueError, binascii.Error)):
        sample_small_gray(NS(seq=1), ('view', 'image/jpeg', 'not-valid-base64!!!'))
    with pytest.raises(ValueError, match='Failed to decode image/jpeg'):
        sample_small_gray(NS(seq=1), ('view', 'image/jpeg', 'AAAA'))


def test_production_responses_and_chat_payloads_carry_short_step_interval_changes(monkeypatch):
    """Actual OpenAI Responses & Chat Completions HTTP JSON payloads expose short-step interval diffs."""
    imgs = {100: _encode_jpg_b64(_textured_bgr(0, 0)), 200: _encode_jpg_b64(_textured_bgr(0, 0))}
    history = ObservationHistory(NS(live_image=lambda frame: ('Gameplay viewport 192x108 px, local origin (0,0)', 'image/jpeg', imgs[frame.seq])))
    history.observe(NS(seq=100, captured=1.0), dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0)), None, [])
    st2 = dict(view='pan', held=[], dispatched=['w'], movement_ms=[('w', 0, 650)], relative_counts=(0, 0), stuck=False)
    f2 = NS(seq=200, captured=2.5)
    obs2 = history.observe(f2, st2, None, [])
    prompt2 = history.describe(f2, st2, [380])

    sent_responses, sent_chat = [], []
    sse_body = 'data: ' + json.dumps({
        'type': 'response.completed',
        'response': {'status': 'completed', 'output': [{
            'type': 'function_call', 'name': 'live_game', 'status': 'completed',
            'arguments': json.dumps(dict(kind='drive', summary='recheck angle', drive=dict(view='pan', keys=[]))),
        }]},
    }) + '\n\n'
    client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False))
    monkeypatch.setattr(client, '_load_provider_config', lambda: {'provider': 'openai', 'apiKey': 'test'})
    monkeypatch.setattr(
        vision_client, 'resolve_provider_request_credentials',
        lambda _cfg: NS(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    monkeypatch.setattr(client._transport, 'request', lambda **kw: (sent_responses.append(json.loads(kw['body'].decode('utf-8'))), CurlResponse(body=sse_body, status_code=200))[1])
    client.decide_live(prompt_text=prompt2, images=obs2.images, controls=['move_relative', 'w'], cancel=None)
    resp_text = sent_responses[0]['input'][0]['content'][0]['text']
    resp_rows = _extract_interval_changes(resp_text)
    assert resp_rows == [dict(interval='100->200', controls=['w'], move_ms={'w': 650}, dx=0, dy=0, frame_diff_gt8=0.0)]

    chat_body = json.dumps({'choices': [{'message': {'tool_calls': [{'type': 'function', 'function': {
        'name': 'live_game',
        'arguments': json.dumps(dict(kind='drive', summary='recheck angle', drive=dict(view='pan', keys=[]))),
    }}]}}]})
    chat_client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False))
    monkeypatch.setattr(chat_client, '_load_provider_config', lambda: {'provider': 'openai_chat', 'apiStyle': 'chat_completions', 'apiKey': 'test'})
    monkeypatch.setattr(chat_client._transport, 'request', lambda **kw: (sent_chat.append(json.loads(kw['body'].decode('utf-8'))), CurlResponse(body=chat_body, status_code=200))[1])
    chat_client.decide_live(prompt_text=prompt2, images=obs2.images, controls=['move_relative', 'w'], cancel=None)
    chat_text = sent_chat[0]['messages'][1]['content'][0]['text']
    assert _extract_interval_changes(chat_text) == resp_rows


R179_KF = Path('.runtime/cu-observe-ceb3f197/keyframes/20261223_025824_765_r179')


@pytest.mark.skipif(not (R179_KF / 'index.json').exists(), reason='local r179 keyframe fixture not present')
def test_real_r179_keyframes_surface_p36_low_diff_p31_high_diff_and_p35_empty_excerpt():
    """Optional local replay directly on saved R179 025824 keyframes (P30-P36)."""
    idx = json.loads((R179_KF / 'index.json').read_text(encoding='utf-8'))
    by_frame = {row['frame']: row for row in idx['frames']}
    history = ObservationHistory(NS(
        live_image=lambda frame: ('evidence', 'image/jpeg', base64.b64encode((R179_KF / by_frame[frame.seq]['image']).read_bytes()).decode('ascii')),
    ))
    descs = {}
    for seq in (3900, 4017, 4135, 4248, 4384, 4512, 4756, 4897):
        row = by_frame[seq]
        f = NS(seq=seq, captured=row['at_ms'] / 1000.0)
        st = dict(
            view='pan', held=row['held'] or [], dispatched=row['prev_dispatched'] or [],
            relative_counts=tuple(row['prev_relative_counts'] or (0, 0)), stuck=bool(row['stuck']),
        )
        history.observe(f, st, None, [])
        descs[seq] = history.describe(f, st, [])

    rows_p31 = {r['interval']: r for r in _extract_interval_changes(descs[4135])}
    assert rows_p31['4017->4135']['controls'] == ['d'] and rows_p31['4017->4135']['frame_diff_gt8'] == 0.723
    rows_p36 = {r['interval']: r for r in _extract_interval_changes(descs[4897])}
    assert rows_p36['4512->4756']['controls'] == [] and rows_p36['4512->4756']['frame_diff_gt8'] == 0.6132
    assert rows_p36['4756->4897']['controls'] == ['w'] and rows_p36['4756->4897']['frame_diff_gt8'] == 0.0006
