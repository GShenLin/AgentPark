"""Portable regression tests for maintained-policy cumulative stillness isolation and 6th-slot reflex retention."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.action_inputs import ActionInputs
from src.computer_use.fast_actor import FastActorConfig, vision_client
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.fast_actor.stillness_evidence import format_observation_context
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.providers.curl_types import CurlResponse


def _textured_bgr(shift_x: int = 0, shift_y: int = 0, *, seed: int = 71,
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


def _shared_writer(controls=('w', 'a', 's', 'd', 'move_relative')):
    edges: list[tuple[str, bool]] = []
    player: set[str] = set()
    now = [0.0]
    inputs = ActionInputs(dict(id=9), None)
    inputs.origin = 0.0
    inputs.player = NS(shared_state=lambda: (len(player), frozenset(player)))
    device = NS(
        verify_reflex=lambda *a: True,
        check=lambda: None,
        relative=lambda dx, dy: None,
        reflex_edge=lambda k, down: edges.append((k, down)),
        relinquish_reflex=lambda k: None,
    )
    scope = NS(max_ms=None, controls=list(controls), area=Box(x=0, y=0, width=192, height=108))
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: now[0])
    return writer, edges, player


def _push(writer, t_ms: int, seq: int, gen: int = 1, *, stuck: bool = False, delay_ms: int = 0):
    writer.clock = writer.feedback.clock = lambda: (t_ms + delay_ms) / 1000.0
    match = DriveMatch(
        score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen,
        offset=None, stuck=stuck,
    )
    sig = Signal(
        revision=1, seq=seq, captured=t_ms / 1000.0, arrived=(t_ms + delay_ms) / 1000.0,
        since=1.0, streak=2, match=match, controls=(),
    )
    writer.tick(sig, 1, Tuning(), lambda: False)


def _section(text: str, marker: str):
    if marker not in text:
        return []
    return json.JSONDecoder().raw_decode(text.split(marker, 1)[1])[0]


def _extract_interval_changes(text: str) -> list[dict]:
    start = text.index('Recent interval changes (')
    arr_start = text.index(': [', start) + 2
    return json.loads(text[arr_start:text.index('].', arr_start) + 1])


def _serialize_both(monkeypatch, prompt: str, images):
    captured = {}
    args = json.dumps(dict(kind='drive', summary='review only', drive=dict(view='pan', keys=[])))
    for api in ('openai', 'openai_chat'):
        cfg = dict(provider=api, apiKey='offline')
        if api == 'openai':
            fn = dict(type='function_call', name='live_game', status='completed', arguments=args)
            body = 'data: ' + json.dumps(
                dict(type='response.completed', response=dict(status='completed', output=[fn]))
            ) + '\n\n'
        else:
            cfg['apiStyle'] = 'chat_completions'
            fn = dict(type='function', function=dict(name='live_game', arguments=args))
            body = json.dumps(dict(choices=[dict(message=dict(tool_calls=[fn]))]))
        cli = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)
        monkeypatch.setattr(
            vision_client, 'resolve_provider_request_credentials',
            lambda _cfg: NS(base_url='https://example.invalid/v1', headers={}),
        )

        def cap(api_name=api, resp_body=body, **kw):
            data = json.loads(kw['body'].decode('utf-8'))
            content = data['input'][0]['content'] if api_name == 'openai' else data['messages'][1]['content']
            captured[api_name] = content[0]['text']
            return CurlResponse(body=resp_body, status_code=200)

        monkeypatch.setattr(cli._transport, 'request', cap)
        cli.decide_live(prompt_text=prompt, images=images, controls=['a', 'd', 'w', 's', 'move_relative'], cancel=None)
    return captured


def _begin_p24(player_overlap: bool = False):
    imgs = {seq: _encode_jpg_b64(_textured_bgr((seq % 11) * 5, 0)) for seq in (
        2786, 2925, 3052, 3152, 3200, 3252, 3300, 3352, 3452, 3552, 3652,
    )}
    history = ObservationHistory(NS(live_image=lambda frame: ('viewport', 'image/jpeg', imgs[frame.seq])))
    writer, edges, player = _shared_writer()
    st0 = writer.review_snapshot(48.905)
    history.observe(NS(seq=2786, captured=48.905), st0, None, [])
    writer.pending = (24, Drive(
        view='pan', keys=['s', 'd'], travel=True,
        on_stillness=dict(steps=[dict(control='d', duration_ms=500), dict(control='w', at_ms=560, duration_ms=650)]),
    ))
    stamps = iter([50231, 50242, 50722, 51224, 51287, 51932])
    raw_edge = writer.device.reflex_edge

    def timed_edge(k, down):
        t = next(stamps)
        writer.clock = writer.feedback.clock = lambda: t / 1000.0
        raw_edge(k, down)

    writer.device.reflex_edge = timed_edge
    _push(writer, 50226, 2864, 24)
    _push(writer, 50703, 2891, 24, stuck=True, delay_ms=9)
    _push(writer, 51224, 2922, 24)
    _push(writer, 51271, 2925, 24, delay_ms=0 if player_overlap else 16)
    st1 = writer.review_snapshot(51.271)
    f1 = NS(seq=2925, captured=51.271)
    history.observe(f1, st1, None, [])
    if player_overlap:
        player.add('w')
        _push(writer, 51287, 2926, 24)
        player.clear()
    _push(writer, 51932, 2961, 24)
    writer.device.reflex_edge = raw_edge
    assert edges.count(('w', True)) == int(not player_overlap)
    return writer, history


@pytest.mark.parametrize('player_overlap', [False, True], ids=['press', 'yield'])
def test_maintained_policy_cumulative_last_stillness_never_backfills_origin_in_both_apis(monkeypatch, player_overlap):
    """Maintaining P24 across F3052 -> F3200 -> P25 stall F3300 keeps cumulative last_stillness isolated from 2786->2925."""
    writer, history = _begin_p24(player_overlap=player_overlap)
    expected = dict(from_frame=2891, policy=24, state='finished')
    expected.update({'yielded': {'w': 'player_overlap'}} if player_overlap else {'presses': {'w': 1}})

    for at, seq in ((53488, 3052), (54800, 3200), (55900, 3300)):
        if seq == 3300:
            writer.pending = (25, Drive(view='pan', keys=['a'], travel=True))
            _push(writer, 55000, 3220, 25)
            _push(writer, at, seq, 25, stuck=True)
        else:
            _push(writer, at, seq, 24)
        state = writer.review_snapshot(at / 1000.0)
        if seq == 3200:
            # Source separation: review_snapshot explicitly delivers empty updates while preserving cumulative last_stillness.
            assert state['stillness_updates'] == []
            assert state['last_stillness']['frame'] == 2891 and state['last_stillness']['state'] == 'finished'
        frame = NS(seq=seq, captured=at / 1000.0)
        obs = history.observe(frame, state, None, [])
        prompt = history.describe(frame, state, [])
        for text in _serialize_both(monkeypatch, prompt, obs.images).values():
            recs = _section(text, 'and player actions): ')
            origin = recs[0]
            assert origin['interval'] == '2786->2925' and origin['reflex_continued'] == ['d']
            assert origin['state'] == 'finished'
            for forbidden in ('after_capture_presses', 'reflex_presses', 'yielded', 'player_assisted'):
                assert forbidden not in origin
            if seq == 3300:
                assert recs[1]['policy'] == 25 and recs[1]['keys'] == ['a']
                assert _section(text, 'Stillness reflex actions in recent intervals: ') == [
                    dict(interval='2925->3052', **expected)
                ]
                assert 'Intervals after latest stillness:' not in text
            else:
                post = _section(text, 'Intervals after latest stillness: ')
                assert post[0]['interval'] == '2925->3052' and post[0]['stillness_reflex'] == [expected]


@pytest.mark.parametrize('later_keys', [[], ['w']], ids=['idle_after', 'short_steps_after'])
def test_sixth_slot_reflex_followup_survives_until_evicted_in_both_apis(monkeypatch, later_keys):
    """When originating stillness exits the 6-interval window and 2925->3052 is slot 0 of 6, keep it once until evicted."""
    writer, history = _begin_p24(player_overlap=False)
    writer.pending = (25, Drive(view='pan', keys=later_keys))
    _push(writer, 52611, 3000, 25)
    for step in range(7):
        at, seq = 53488 + step * 1000, 3052 + step * 100
        _push(writer, at, seq, 25)
        state = writer.review_snapshot(at / 1000.0)
        frame = NS(seq=seq, captured=at / 1000.0)
        obs = history.observe(frame, state, None, [])
        prompt = history.describe(frame, state, [])
        stored = [row['interval'] for row in history._intervals if row['stillness_reflex']]
        assert stored == (['2925->3052'] if step < 6 else [])
        for text in _serialize_both(monkeypatch, prompt, obs.images).values():
            assert text.count('"from_frame":2891') == len(stored)
            if step == 5:
                assert not history._stillness_by_key and 'Recent stillness (' not in text
                assert _section(text, 'Stillness reflex actions in recent intervals: ') == [
                    dict(interval='2925->3052', from_frame=2891, policy=24, state='finished', presses={'w': 1})
                ]
                if later_keys:
                    rows = _extract_interval_changes(text)
                    assert len(rows) == 5 and all('stillness_reflex' not in r for r in rows)
                else:
                    assert 'Recent interval changes (' not in text
            elif step == 6:
                assert 'Recent stillness (' not in text
                assert 'Stillness reflex actions in recent intervals:' not in text


def test_uncarried_unmeasured_followup_combat_silence_and_aligned_record_guard():
    """Unmeasured in-window follow-ups stay attributed without fake visual fields; measuring=True stays silent."""
    unmeasured_row = dict(
        interval='2925->3052', from_frame=2925, to_frame=3052, controls=[], move_ms=None, dx=0, dy=0,
        frame_diff_gt8=None, feature_motion_px=None, stillness=[],
        stillness_reflex=[dict(from_frame=2891, policy=24, state='finished', yielded={'w': 'player_overlap'})],
        active_stillness_reflex=False, player_assisted=True, withheld=False, interrupted=None,
    )
    out = format_observation_context([unmeasured_row], 3052, measuring=False)
    assert 'Recent stillness (' not in out and 'Recent interval changes (' not in out
    assert 'frame_diff_gt8' not in out
    assert _section(out, 'Stillness reflex actions in recent intervals: ') == [
        dict(interval='2925->3052', from_frame=2891, policy=24, state='finished', yielded={'w': 'player_overlap'})
    ]
    assert format_observation_context([unmeasured_row], 3052, measuring=True) == ''

    # Defense-in-depth: even if a manual caller omits stillness_updates and passes cumulative last_stillness,
    # an already-aligned record refuses cumulative backfill.
    imgs = {seq: _encode_jpg_b64(_textured_bgr(seq % 10, 0)) for seq in (100, 110, 120)}
    history = ObservationHistory(NS(live_image=lambda frame: ('viewport', 'image/jpeg', imgs[frame.seq])))
    history.observe(NS(seq=100, captured=1.0), dict(held=[], view='pan', dispatched=[], relative_counts=(0, 0)), None, [])
    aligned_ev = dict(
        frame=105, policy=1, keys=['w'], held_ms=500, state='active',
        reflex_edges_aligned=True, interval_continued=['w'], after_capture_presses={'d': 1},
    )
    history.observe(
        NS(seq=110, captured=2.0),
        dict(held=[], view='pan', dispatched=['w'], relative_counts=(0, 0), stillness_updates=[aligned_ev]),
        None, [],
    )
    stale_cumulative = dict(
        frame=105, policy=1, keys=['w'], held_ms=500, state='finished',
        presses={'d': 1}, yielded={'d': 'player_overlap'},
    )
    f120 = NS(seq=120, captured=3.0)
    st120 = dict(held=[], view='pan', dispatched=[], relative_counts=(0, 0), last_stillness=stale_cumulative)
    history.observe(f120, st120, None, [])
    rec = _section(history.describe(f120, st120, []), 'and player actions): ')[0]
    assert rec['state'] == 'finished' and rec['reflex_continued'] == ['w']
    assert 'reflex_presses' not in rec and 'yielded' not in rec and 'player_assisted' not in rec
