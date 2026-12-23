"""Portable regression tests for preserving stillness reflex follow-up attribution across consecutive stalls."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace as NS

import cv2
import numpy as np

from src.computer_use.action_inputs import ActionInputs
from src.computer_use.fast_actor import FastActorConfig, vision_client
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.providers.curl_types import CurlResponse


def _textured_bgr(shift_x: int = 0, shift_y: int = 0, *, seed: int = 53,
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


def _extract_json_after(text: str, marker: str):
    start = text.index(marker) + len(marker)
    return json.loads(text[start:text.index('].', start) + 1])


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


def _setup_p24_post_capture_reflex(writer, history, stamps):
    st0 = writer.review_snapshot(48.905)
    history.observe(NS(seq=2786, captured=48.905), st0, None, [])
    writer.pending = (24, Drive(
        view='pan', keys=['s', 'd'], travel=True,
        on_stillness=dict(steps=[dict(control='d', duration_ms=500), dict(control='w', at_ms=560, duration_ms=650)]),
    ))
    raw_edge = writer.device.reflex_edge

    def timed_edge(k, down):
        t = next(stamps)
        writer.clock = writer.feedback.clock = lambda: t / 1000.0
        raw_edge(k, down)

    writer.device.reflex_edge = timed_edge
    _push(writer, 50226, 2864, 24)
    _push(writer, 50703, 2891, 24, stuck=True, delay_ms=9)
    _push(writer, 51224, 2922, 24)
    _push(writer, 51271, 2925, 24, delay_ms=16)  # w presses at 51287ms (> capture 51271ms)
    st1 = writer.review_snapshot(51.271)
    assert st1['actor_actions']['actions'] == [['s', 50231, 491, False, False], ['d', 50242, 982, False, False]]
    f1 = NS(seq=2925, captured=51.271)
    history.observe(f1, st1, None, [])
    return st1


def test_consecutive_stillness_preserves_prior_reflex_attribution_in_both_apis(monkeypatch):
    """Same-interval consecutive stall keeps P24's w follow-up without backfilling P24 or attaching it to P25."""
    imgs = {
        2786: _encode_jpg_b64(_textured_bgr(0, 0)),
        2925: _encode_jpg_b64(_textured_bgr(3, 0)),
        3052: _encode_jpg_b64(_textured_bgr(3, 0)),
    }
    history = ObservationHistory(NS(live_image=lambda frame: ('viewport', 'image/jpeg', imgs[frame.seq])))
    w, _, _ = _shared_writer()
    stamps = iter([50231, 50242, 50722, 51224, 51287, 51932, 52611, 53488])
    _setup_p24_post_capture_reflex(w, history, stamps)

    # P24's w finishes in 2925->3052, then P25 holds 'a' and stalls at F3052 in the same interval.
    _push(w, 51932, 2961, 24)
    w.pending = (25, Drive(view='pan', keys=['a'], travel=True))
    _push(w, 52611, 3000, 25)
    w.partner.actor.record(52621, None, False, dx=404)
    w.partner.actor.record(53278, None, False, dx=404)
    _push(w, 53488, 3052, 25, stuck=True)

    st2 = w.review_snapshot(53.488)
    assert st2['actor_actions']['actions'] == [['w', 51287, 645, False, False], ['a', 52611, 877, False, False]]
    updates = st2['stillness_updates']
    assert [u['frame'] for u in updates] == [2891, 3052]
    assert updates[0]['state'] == 'finished' and updates[0]['interval_presses'] == {'w': 1}
    assert updates[1]['state'] == 'stopped' and updates[1]['keys'] == ['a']

    f2 = NS(seq=3052, captured=53.488)
    obs2 = history.observe(f2, st2, None, [])
    prompt2 = history.describe(f2, st2, [])
    payloads = _serialize_both(monkeypatch, prompt2, obs2.images)
    for text in payloads.values():
        recs = _extract_json_after(text, 'and player actions): ')
        assert len(recs) == 2
        assert recs[0]['interval'] == '2786->2925' and recs[0]['frame'] == 2891 and recs[0]['policy'] == 24
        assert recs[0]['keys'] == ['d', 's'] and recs[0]['state'] == 'finished'
        assert recs[0]['reflex_continued'] == ['d']
        assert 'reflex_presses' not in recs[0] and 'after_capture_presses' not in recs[0]
        assert recs[1]['interval'] == '2925->3052' and recs[1]['frame'] == 3052 and recs[1]['policy'] == 25
        assert recs[1]['keys'] == ['a'] and recs[1]['state'] == 'stopped'
        assert 'reflex_presses' not in recs[1] and 'reflex_continued' not in recs[1]

        followups = _extract_json_after(text, 'Stillness reflex actions in recent intervals: ')
        assert followups == [
            dict(interval='2925->3052', from_frame=2891, policy=24, state='finished', presses={'w': 1})
        ]
        assert 'Intervals after latest stillness:' not in text


def test_earlier_interval_followup_survives_later_stillness_without_duplication(monkeypatch):
    """A follow-up shown after P24 stays visible when a later interval stalls, and never duplicates post-stillness."""
    imgs = {
        2786: _encode_jpg_b64(_textured_bgr(0, 0)),
        2925: _encode_jpg_b64(_textured_bgr(2, 0)),
        3052: _encode_jpg_b64(_textured_bgr(45, 0)),
        3200: _encode_jpg_b64(_textured_bgr(45, 0)),
        3300: _encode_jpg_b64(_textured_bgr(85, 0)),
    }
    history = ObservationHistory(NS(live_image=lambda frame: ('viewport', 'image/jpeg', imgs[frame.seq])))
    w, _, _ = _shared_writer()
    stamps = iter([50231, 50242, 50722, 51224, 51287, 51932, 54000, 54800, 55200, 55800])
    _setup_p24_post_capture_reflex(w, history, stamps)

    # Interval 2 (2925->3052): P24's w finishes, P25 has no stillness -> shown under Intervals after latest stillness.
    _push(w, 51932, 2961, 24)
    w.pending = (25, Drive(view='pan', keys=[]))
    _push(w, 53488, 3052, 25)
    st2 = w.review_snapshot(53.488)
    f2 = NS(seq=3052, captured=53.488)
    history.observe(f2, st2, None, [])
    prompt2 = history.describe(f2, st2, [])
    assert 'Stillness reflex actions in recent intervals:' not in prompt2
    post2 = _extract_json_after(prompt2, 'Intervals after latest stillness: ')
    assert len(post2) == 1 and post2[0]['stillness_reflex'] == [
        dict(from_frame=2891, policy=24, state='finished', presses={'w': 1})
    ]

    # Interval 3 (3052->3200): P26 stalls on 'a' -> 2925->3052 follow-up moves into prior reflex section without loss.
    w.pending = (26, Drive(view='pan', keys=['a'], travel=True))
    _push(w, 54000, 3100, 26)
    _push(w, 54800, 3200, 26, stuck=True)
    st3 = w.review_snapshot(54.800)
    f3 = NS(seq=3200, captured=54.800)
    obs3 = history.observe(f3, st3, None, [])
    prompt3 = history.describe(f3, st3, [])
    for text in _serialize_both(monkeypatch, prompt3, obs3.images).values():
        recs3 = _extract_json_after(text, 'and player actions): ')
        assert [(r['interval'], r['policy'], r['keys']) for r in recs3] == [
            ('2786->2925', 24, ['d', 's']),
            ('3052->3200', 26, ['a']),
        ]
        assert 'reflex_presses' not in recs3[0] and 'reflex_presses' not in recs3[1]
        assert _extract_json_after(text, 'Stillness reflex actions in recent intervals: ') == [
            dict(interval='2925->3052', from_frame=2891, policy=24, state='finished', presses={'w': 1})
        ]
        assert 'Intervals after latest stillness:' not in text

    # Interval 4 (3200->3300): P27 moves freely -> prior follow-up stays disjoint from Intervals after latest stillness.
    w.pending = (27, Drive(view='pan', keys=['d'], travel=True))
    _push(w, 55200, 3250, 27)
    _push(w, 55800, 3300, 27)
    st4 = w.review_snapshot(55.800)
    f4 = NS(seq=3300, captured=55.800)
    history.observe(f4, st4, None, [])
    prompt4 = history.describe(f4, st4, [])
    assert _extract_json_after(prompt4, 'Stillness reflex actions in recent intervals: ') == [
        dict(interval='2925->3052', from_frame=2891, policy=24, state='finished', presses={'w': 1})
    ]
    post4 = _extract_json_after(prompt4, 'Intervals after latest stillness: ')
    assert [row['interval'] for row in post4] == ['3200->3300']


def test_player_yield_on_prior_reflex_stays_attributed_to_origin_without_polluting_new_stillness():
    """If P24's delayed reflex yields to the player in 2925->3052 and P25 also stalls, yield maps to P24 not P25."""
    imgs = {
        2786: _encode_jpg_b64(_textured_bgr(0, 0)),
        2925: _encode_jpg_b64(_textured_bgr(2, 0)),
        3052: _encode_jpg_b64(_textured_bgr(2, 0)),
    }
    history = ObservationHistory(NS(live_image=lambda frame: ('viewport', 'image/jpeg', imgs[frame.seq])))
    w, _, player = _shared_writer()
    stamps = iter([50231, 50242, 50722, 51224, 52611, 53488])
    st0 = w.review_snapshot(48.905)
    history.observe(NS(seq=2786, captured=48.905), st0, None, [])
    w.pending = (24, Drive(
        view='pan', keys=['s', 'd'], travel=True,
        on_stillness=dict(steps=[dict(control='d', duration_ms=500), dict(control='w', at_ms=560, duration_ms=650)]),
    ))
    raw_edge = w.device.reflex_edge

    def timed_edge(k, down):
        t = next(stamps)
        w.clock = w.feedback.clock = lambda: t / 1000.0
        raw_edge(k, down)

    w.device.reflex_edge = timed_edge
    _push(w, 50226, 2864, 24)
    _push(w, 50703, 2891, 24, stuck=True, delay_ms=9)
    _push(w, 51224, 2922, 24)
    _push(w, 51271, 2925, 24)  # Capture BEFORE w is due (51282ms).
    st1 = w.review_snapshot(51.271)
    history.observe(NS(seq=2925, captured=51.271), st1, None, [])

    # Player holds 'w' when P24's delayed w fires at 51287ms -> P24 yields 'w' to player_overlap.
    player.add('w')
    _push(w, 51287, 2926, 24)
    player.clear()
    _push(w, 51932, 2961, 24)

    # P25 holds 'a' and stalls at F3052 in the same 2925->3052 interval.
    w.pending = (25, Drive(view='pan', keys=['a'], travel=True))
    _push(w, 52611, 3000, 25)
    _push(w, 53488, 3052, 25, stuck=True)

    st2 = w.review_snapshot(53.488)
    f2 = NS(seq=3052, captured=53.488)
    history.observe(f2, st2, None, [])
    prompt2 = history.describe(f2, st2, [])

    recs = _extract_json_after(prompt2, 'and player actions): ')
    assert len(recs) == 2
    assert recs[0]['interval'] == '2786->2925' and recs[0]['policy'] == 24 and recs[0]['state'] == 'finished'
    assert 'yielded' not in recs[0] and 'player_assisted' not in recs[0] and 'reflex_presses' not in recs[0]
    assert recs[1]['interval'] == '2925->3052' and recs[1]['policy'] == 25 and recs[1]['keys'] == ['a']
    assert recs[1]['player_assisted'] is True and 'yielded' not in recs[1]

    followups = _extract_json_after(prompt2, 'Stillness reflex actions in recent intervals: ')
    assert followups == [
        dict(interval='2925->3052', from_frame=2891, policy=24, state='finished', yielded={'w': 'player_overlap'})
    ]
    assert 'Intervals after latest stillness:' not in prompt2


def test_window_eviction_preserves_in_window_followup_and_drops_expired_entries():
    """Follow-ups remain attributable while inside the rolling window, never resurrect evicted stalls, and expire cleanly."""
    imgs = {seq: _encode_jpg_b64(_textured_bgr(seq % 70, 0, seed=61)) for seq in range(100, 260, 10)}
    history = ObservationHistory(NS(live_image=lambda frame: ('viewport', 'image/jpeg', imgs[frame.seq])))

    def base_state(controls, updates=()):
        return dict(
            held=[], view='pan', dispatched=list(controls), relative_counts=(0, 0),
            stillness_updates=list(updates),
        )

    # Baseline + Interval 0 (100->110): P1 F105 stalls.
    history.observe(NS(seq=100, captured=1.0), base_state([]), None, [])
    ev_start = dict(frame=105, policy=1, keys=['w'], held_ms=520, state='active', reflex_edges_aligned=True)
    history.observe(NS(seq=110, captured=2.0), base_state(['w'], [ev_start]), None, [])

    # Interval 1 (110->120): idle while reflex is pending; Interval 2 (120->130): reflex executes 'd'.
    history.observe(NS(seq=120, captured=3.0), base_state([]), None, [])
    ev_mid = dict(
        frame=105, policy=1, keys=['w'], held_ms=520, state='active',
        reflex_edges_aligned=True, interval_presses={'d': 1},
    )
    history.observe(NS(seq=130, captured=4.0), base_state(['d'], [ev_mid]), None, [])

    # Push 4 more intervals (130->140 .. 160->170) so 100->110 rolls off the 6-interval window and _stillness_by_key empties.
    for idx, seq in enumerate((140, 150, 160, 170), start=5):
        history.observe(NS(seq=seq, captured=float(idx)), base_state(['w']), None, [])
    assert history._stillness_by_key == {}
    prompt170 = history.describe(NS(seq=170, captured=8.0), base_state(['w']), [])
    assert 'Recent stillness' not in prompt170
    by_170 = {row['interval']: row for row in _extract_interval_changes(prompt170)}
    assert by_170['120->130']['stillness_reflex'] == [
        dict(from_frame=105, policy=1, state='active', presses={'d': 1})
    ]

    # Interval 7 (170->180): a late final edge from already-evicted F105 arrives after _stillness_by_key is empty.
    ev_late = dict(
        frame=105, policy=1, keys=['w'], held_ms=520, state='finished',
        reflex_edges_aligned=True, interval_yielded={'e': 'player_overlap'},
    )
    f180 = NS(seq=180, captured=9.0)
    st180 = base_state([], [ev_late])
    history.observe(f180, st180, None, [])
    prompt180 = history.describe(f180, st180, [])

    # Originating stall (F105) was evicted and MUST NOT be resurrected as a new stillness record.
    # 120->130 is now at slot 0 of 6 (outside the 5-row short-step cap) so it is preserved once in
    # Stillness reflex actions in recent intervals while 170->180 is carried once in Recent interval changes.
    assert 'Recent stillness' not in prompt180
    assert _extract_json_after(prompt180, 'Stillness reflex actions in recent intervals: ') == [
        dict(interval='120->130', from_frame=105, policy=1, state='active', presses={'d': 1})
    ]
    rows180 = _extract_interval_changes(prompt180)
    assert len(rows180) == 5
    by_interval = {row['interval']: row for row in rows180}
    assert '120->130' not in by_interval
    assert by_interval['170->180']['stillness_reflex'] == [
        dict(from_frame=105, policy=1, state='finished', yielded={'e': 'player_overlap'})
    ]
    assert by_interval['170->180']['player_assisted'] is True

    # Push 6 more plain intervals (180->190 .. 230->240) so every follow-up interval also rolls off.
    for idx, seq in enumerate((190, 200, 210, 220, 230, 240), start=10):
        f = NS(seq=seq, captured=float(idx))
        st = base_state(['w'])
        history.observe(f, st, None, [])
    prompt240 = history.describe(NS(seq=240, captured=15.0), base_state(['w']), [])
    assert 'Recent stillness' not in prompt240
    assert 'Stillness reflex actions' not in prompt240
    rows240 = _extract_interval_changes(prompt240)
    assert all('stillness_reflex' not in row for row in rows240)
