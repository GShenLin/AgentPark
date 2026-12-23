"""Portable regression tests for stillness capture boundaries, interval-scoped withholding, and suspend sync."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace as NS

import cv2
import numpy as np

from src.computer_use.action_inputs import ActionInputs
from src.computer_use.fast_actor import FastActorConfig, vision_client
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.realtime.bar_state import BarReading
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.drive_vision import DriveDetector
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.providers.curl_types import CurlResponse
from tests.test_computer_use_live_cadence import scheduler_fixture


def _textured_bgr(shift_x: int = 0, shift_y: int = 0, *, seed: int = 41,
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


def _push(writer, t_ms: int, seq: int, gen: int = 1, *, stuck: bool = False, resources=(), delay_ms: int = 0):
    writer.clock = writer.feedback.clock = lambda: (t_ms + delay_ms) / 1000.0
    m = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen,
                   offset=None, stuck=stuck, resources=resources)
    sig = Signal(revision=1, seq=seq, captured=t_ms / 1000.0, arrived=(t_ms + delay_ms) / 1000.0,
                 since=1.0, streak=2, match=m, controls=())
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
            body = 'data: ' + json.dumps(dict(type='response.completed', response=dict(status='completed', output=[fn]))) + '\n\n'
        else:
            cfg['apiStyle'] = 'chat_completions'
            fn = dict(type='function', function=dict(name='live_game', arguments=args))
            body = json.dumps(dict(choices=[dict(message=dict(tool_calls=[fn]))]))
        cli = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)
        monkeypatch.setattr(vision_client, 'resolve_provider_request_credentials',
                            lambda _cfg: NS(base_url='https://example.invalid/v1', headers={}))

        def cap(api_name=api, resp_body=body, **kw):
            data = json.loads(kw['body'].decode('utf-8'))
            content = data['input'][0]['content'] if api_name == 'openai' else data['messages'][1]['content']
            captured[api_name] = content[0]['text']
            return CurlResponse(body=resp_body, status_code=200)

        monkeypatch.setattr(cli._transport, 'request', cap)
        cli.decide_live(prompt_text=prompt, images=images, controls=['d', 'w', 's', 'move_relative'], cancel=None)
    return captured


def test_delayed_multistep_reflex_splits_pre_held_continuation_and_post_capture_press_in_payloads(monkeypatch):
    """Portable reproduction of R174 P24 capture order: d continued <= F2925, w pressed 16ms after F2925."""
    imgs = {
        2786: _encode_jpg_b64(_textured_bgr(0, 0)),
        2925: _encode_jpg_b64(_textured_bgr(4, 0)),
        3052: _encode_jpg_b64(_textured_bgr(60, 0)),
    }
    history = ObservationHistory(NS(live_image=lambda frame: ('viewport', 'image/jpeg', imgs[frame.seq])))
    w, _, _ = _shared_writer()

    # Baseline frame 2786.
    st0 = w.review_snapshot(48.905)
    history.observe(NS(seq=2786, captured=48.905), st0, None, [])

    w.pending = (24, Drive(
        view='pan', keys=['s', 'd'], travel=True,
        on_stillness=dict(steps=[dict(control='d', duration_ms=500), dict(control='w', at_ms=560, duration_ms=650)]),
    ))
    stamps = iter([50231, 50242, 50722, 51224, 51287, 51932])
    raw_edge = w.device.reflex_edge

    def timed_edge(k, down):
        t = next(stamps)
        w.clock = w.feedback.clock = lambda: t / 1000.0
        raw_edge(k, down)

    w.device.reflex_edge = timed_edge
    _push(w, 50226, 2864, 24)
    _push(w, 50703, 2891, 24, stuck=True, delay_ms=9)
    _push(w, 51224, 2922, 24)
    _push(w, 51271, 2925, 24, delay_ms=16)  # w pressed at 51287ms (> capture 51271ms)

    st1 = w.review_snapshot(51.271)
    assert st1['actor_actions']['actions'] == [['s', 50231, 491, False, False], ['d', 50242, 982, False, False]]
    f1 = NS(seq=2925, captured=51.271)
    obs1 = history.observe(f1, st1, None, [])
    prompt1 = history.describe(f1, st1, [])
    payloads1 = _serialize_both(monkeypatch, prompt1, obs1.images)
    for text in payloads1.values():
        recs1 = _extract_json_after(text, 'and player actions): ')
        assert len(recs1) == 1
        assert recs1[0]['interval'] == '2786->2925' and recs1[0]['keys'] == ['d', 's']
        assert recs1[0]['reflex_continued'] == ['d']
        assert 'reflex_presses' not in recs1[0]
        assert recs1[0]['after_capture_presses'] == {'w': 1}
        assert recs1[0]['state'] == 'active'

    # Complete w (51932ms) and turn camera before F3052 (53488ms).
    _push(w, 51932, 2961, 24)
    w.pending = (25, Drive(view='pan', keys=[]))
    _push(w, 52611, 3000, 25)
    w.partner.actor.record(52621, None, False, dx=404)
    w.partner.actor.record(53278, None, False, dx=404)
    _push(w, 53488, 3052, 25)

    st2 = w.review_snapshot(53.488)
    assert st2['actor_actions']['actions'] == [['w', 51287, 645, False, False]]
    f2 = NS(seq=3052, captured=53.488)
    obs2 = history.observe(f2, st2, None, [])
    prompt2 = history.describe(f2, st2, [])
    payloads2 = _serialize_both(monkeypatch, prompt2, obs2.images)
    for text in payloads2.values():
        recs2 = _extract_json_after(text, 'and player actions): ')
        assert len(recs2) == 1
        assert recs2[0]['interval'] == '2786->2925' and recs2[0]['state'] == 'finished'
        assert recs2[0]['reflex_continued'] == ['d']
        assert 'reflex_presses' not in recs2[0] and 'after_capture_presses' not in recs2[0]
        post2 = _extract_json_after(text, 'Intervals after latest stillness: ')
        assert len(post2) == 1 and post2[0]['interval'] == '2925->3052'
        assert 'stillness_reflex_executed' in post2[0]['status'] and 'camera_turned' in post2[0]['status']
        assert post2[0]['stillness_reflex'] == [dict(from_frame=2891, policy=24, state='finished', presses={'w': 1})]


def test_same_key_across_intervals_and_later_interval_player_yield_do_not_backfill():
    """Same key tapped in two intervals and player yield on delayed step 2 stay in their true intervals."""
    imgs = {i: _encode_jpg_b64(_textured_bgr(i * 3, 0)) for i in (100, 200, 300, 400, 500, 600)}
    # 1) Same key 'w' pressed once before capture 200 and once after capture 200.
    w1, _, _ = _shared_writer()
    h1 = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', imgs[frame.seq])))
    h1.observe(NS(seq=100, captured=1.0), w1.review_snapshot(1.0), None, [])
    w1.pending = (1, Drive(
        view='pan', keys=['s'], travel=True,
        on_stillness=dict(steps=[dict(control='w', at_ms=0, duration_ms=100, count=2, every_ms=300)]),
    ))
    _push(w1, 1050, 105, 1)
    _push(w1, 1600, 160, 1, stuck=True)  # 1st 'w' press at 1600ms
    _push(w1, 1720, 172, 1)              # 1st 'w' release
    st_a = w1.review_snapshot(1.75)
    h1.observe(NS(seq=200, captured=1.75), st_a, None, [])
    _push(w1, 1920, 192, 1)              # 2nd 'w' press at 1920ms (> 1750ms)
    _push(w1, 2050, 205, 1)              # 2nd 'w' release -> finished
    st_b = w1.review_snapshot(2.10)
    h1.observe(NS(seq=300, captured=2.10), st_b, None, [])
    desc_b = h1.describe(NS(seq=300, captured=2.10), st_b, [])
    recs = _extract_json_after(desc_b, 'and player actions): ')
    post = _extract_json_after(desc_b, 'Intervals after latest stillness: ')
    assert recs[0]['reflex_presses'] == {'w': 1} and recs[0]['state'] == 'finished'
    assert post[0]['stillness_reflex'] == [dict(from_frame=160, policy=1, state='finished', presses={'w': 1})]

    # 2) Step 1 'd' succeeds cleanly in interval 1; player blocks delayed step 2 'w' in interval 2.
    w2, _, player = _shared_writer()
    h2 = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', imgs[frame.seq])))
    h2.observe(NS(seq=400, captured=1.0), w2.review_snapshot(1.0), None, [])
    w2.pending = (1, Drive(
        view='pan', keys=['s'], travel=True,
        on_stillness=dict(steps=[dict(control='d', duration_ms=120), dict(control='w', at_ms=250, duration_ms=150)]),
    ))
    _push(w2, 1050, 405, 1)
    _push(w2, 1600, 460, 1, stuck=True)  # 'd' pressed at 1600ms
    _push(w2, 1730, 473, 1)              # 'd' released
    st_c = w2.review_snapshot(1.75)
    h2.observe(NS(seq=500, captured=1.75), st_c, None, [])
    player.add('s')                      # opposes 'w' in interval 2!
    _push(w2, 1870, 487, 1)              # 'w' yields player_overlap at 1870ms
    _push(w2, 2050, 505, 1)              # finished
    st_d = w2.review_snapshot(2.10)
    h2.observe(NS(seq=600, captured=2.10), st_d, None, [])
    desc_d = h2.describe(NS(seq=600, captured=2.10), st_d, [])
    recs2 = _extract_json_after(desc_d, 'and player actions): ')
    post2 = _extract_json_after(desc_d, 'Intervals after latest stillness: ')
    assert recs2[0]['reflex_presses'] == {'d': 1}
    assert 'yielded' not in recs2[0] and 'player_assisted' not in recs2[0]
    assert post2[0]['stillness_reflex'] == [dict(from_frame=460, policy=1, state='finished', yielded={'w': 'player_overlap'})]
    assert 'player_assisted' in post2[0]['status']


def test_old_withheld_states_do_not_leak_while_persistent_resource_block_is_preserved():
    """Stale withheld_states never mark later policies withheld; ongoing blocks still report withheld."""
    imgs = {i: _encode_jpg_b64(_textured_bgr(i % 40, 0)) for i in (101, 130, 163, 240, 310, 360)}
    block_a = (BarReading(0, (0, 0, 100, 12), 0.2, 'refilling', ('a',)),)

    # 1) Stillness & post-stillness path (matches review probe old_withheld + persistent block counterexample).
    w, _, _ = scheduler_fixture()
    h = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', imgs[frame.seq])))
    w.pending = (1, Drive(view='pan', keys=['a'], travel=True))
    _push(w, 1000, 100, 1, resources=block_a)
    st1 = w.review_snapshot(1.01)
    h.observe(NS(seq=101, captured=1.01), st1, None, [])
    assert st1['withheld_states'][0]['controls'] == ['a'] and st1['interval_blocked_controls'] == ['a']

    # Persistent block on the NEXT review of Policy 1 must STILL report withheld!
    _push(w, 1290, 129, 1, resources=block_a)
    st1b = w.review_snapshot(1.30)
    h.observe(NS(seq=130, captured=1.30), st1b, None, [])
    assert st1b['interval_blocked_controls'] == ['a'] and h._intervals[-1]['withheld'] is True

    # Policy 2 ('w' stalls) and Policy 3 ('d' moves) have NO block -> must NOT be marked withheld,
    # while historical withheld_states remains intact in state snapshot.
    w.pending = (2, Drive(view='pan', keys=['w'], travel=True))
    _push(w, 1400, 140, 2)
    _push(w, 1910, 161, 2, stuck=True)
    _push(w, 1930, 163, 2)
    st2 = w.review_snapshot(1.93)
    h.observe(NS(seq=163, captured=1.93), st2, None, [])
    desc2 = h.describe(NS(seq=163, captured=1.93), st2, [])
    assert st2['withheld_states'][0]['controls'] == ['a']
    recs2 = _extract_json_after(desc2, 'and player actions): ')
    assert 'withheld' not in recs2[0]

    w.pending = (3, Drive(view='pan', keys=['d'], travel=True))
    _push(w, 2200, 220, 3)
    _push(w, 2400, 240, 3)
    st3 = w.review_snapshot(2.40)
    h.observe(NS(seq=240, captured=2.40), st3, None, [])
    post3 = _extract_json_after(h.describe(NS(seq=240, captured=2.40), st3, []), 'Intervals after latest stillness: ')
    assert 'withheld' not in post3[0]['status'] and post3[0]['status'] == ['no_stillness']

    # 2) Short-step path (no stillness): stale withheld_states from Policy 1 never contaminates Policy 2.
    w_short, _, _ = scheduler_fixture()
    h_short = ObservationHistory(NS(live_image=lambda frame: ('view', 'image/jpeg', imgs[frame.seq])))
    w_short.pending = (1, Drive(view='pan', keys=['a'], keys_ms=400))
    _push(w_short, 1000, 100, 1, resources=block_a)
    h_short.observe(NS(seq=101, captured=1.01), w_short.review_snapshot(1.01), None, [])
    w_short.pending = (2, Drive(view='pan', keys=['w'], keys_ms=400))
    _push(w_short, 1600, 300, 2)
    _push(w_short, 2100, 310, 2)
    st_s2 = w_short.review_snapshot(2.10)
    h_short.observe(NS(seq=310, captured=2.10), st_s2, None, [])
    rows = _extract_interval_changes(h_short.describe(NS(seq=310, captured=2.10), st_s2, []))
    assert rows[-1]['controls'] == ['w'] and 'withheld' not in rows[-1]


def test_suspend_clears_travel_and_detector_motion_preventing_false_stillness_while_preserving_real_post_resume_stall():
    """Real DriveDetector + DriveScheduler: focus loss breaks movement span; genuine post-resume stall still fires."""
    w, edges, _ = scheduler_fixture()
    pic_bgr = _textured_bgr(0, 0, seed=77, width=160, height=90)
    pic_bgra = cv2.cvtColor(pic_bgr, cv2.COLOR_BGR2BGRA)
    raw_jpg = base64.b64decode(_encode_jpg_b64(pic_bgr))
    h, width = pic_bgra.shape[:2]
    ref = NS(rect=(0, 0, width, h), image_width=width, image_height=h, reference_image=raw_jpg, pixels=pic_bgra)
    scope = NS(area=Box(x=0, y=0, width=width, height=h), anchor=None, threshold=0.8, status_region=None)
    w.detector = DriveDetector(ref, scope, clock=lambda: w.clock())
    w.detector.publish(1, None)
    w.pending = (1, Drive(view='pan', keys=['w'], travel=True))

    def tick_at(ms: int, seq: int):
        w.clock = w.feedback.clock = lambda: ms / 1000.0
        match, _ = w.detector.detect(pic_bgra)
        sig = Signal(revision=1, seq=seq, captured=ms / 1000.0, arrived=ms / 1000.0,
                     since=1.0, streak=2, match=match, controls=())
        w.tick(sig, 1, Tuning(), lambda: False)
        return match

    tick_at(1000, 100)
    tick_at(1080, 108)
    assert w.down == {'w'} and w.travel.held_since == 1.0 and w.detector._direction == frozenset({'w'})

    w.clock = w.feedback.clock = lambda: 1.10
    w.suspend(1.10)
    assert w.down == set() and w.travel.held_keys == () and w.travel.held_since is None
    assert w.detector._direction == frozenset()

    # Resume at 1620ms on same static frame: must NOT splice 1000->1620 into a false stillness!
    resumed_match = tick_at(1620, 162)
    assert resumed_match.stuck is False
    assert w.down == {'w'} and w.travel.held_since == 1.62 and w.stats()['stillness_stops'] == 0
    tick_at(1650, 165)
    assert w.stats()['stillness_stops'] == 0 and edges == [('w', True), ('w', False), ('w', True)]

    # Continuing uninterrupted on the same static frame for >= 450ms after 1620ms triggers REAL stillness with true held_ms!
    for ms, seq in ((1700, 170), (1850, 185), (2000, 200), (2130, 213)):
        tick_at(ms, seq)
    assert w.stats()['stillness_stops'] == 1
    ev = w.stats()['stillness_events'][0]
    assert ev['keys'] == ['w'] and 450 <= ev['held_ms'] <= 560


def test_resource_recovery_cycle_and_cooperative_withheld_on_short_steps():
    """Real ShortHorizon resource recovery + real CooperativePlay withheld both scope strictly to their interval."""
    from src.computer_use.realtime.color_cues import ColorOnsets
    from src.computer_use.realtime.directions import STANDARD
    from src.computer_use.realtime.short_horizon import ShortHorizon
    from tests.test_computer_use_resource_cycle import bar, read

    # 1) Real ShortHorizon + ColorOnsets resource cycle: blocked -> still blocked -> recovered -> clean move.
    w, _, _ = scheduler_fixture()
    w.short = ShortHorizon(frozenset(), w.scope.controls, lambda *a: None)
    w.short.directions = STANDARD
    w.short.publish(1, None)
    w.pending = (1, Drive(view='pan', keys=['w'], button='mouse_left', hold_ms=200, interval_ms=300))
    sensor = ColorOnsets([bar()], 1.0)
    pix = np.zeros((54, 96, 4), np.uint8)
    h = ObservationHistory(NS(live_image=lambda f: ('probe', '', '')))

    def step(t: float, fill: int, gen: int = 1):
        reading, _ = read(sensor, fill)
        w.clock = w.feedback.clock = lambda: t
        m = DriveMatch(1.0, 0, 0, 1.0, None, gen, None, resources=(reading,))
        w.tick(Signal(round(1000 * t), t, t, 1, m, {}, None, 0), 1, Tuning(), lambda: False)

    def rev(t: float):
        st = w.review_snapshot(t)
        f = NS(seq=round(1000 * t), captured=t, pixels=pix)
        h.observe(f, st, None, [])
        return st, h.describe(f, st, [])

    step(1.0, 100); rev(1.0)
    step(1.05, 0); step(1.25, 40); st_blk1, _ = rev(1.25)
    step(1.40, 70); st_blk2, _ = rev(1.40)           # still blocked on next review!
    step(1.50, 95); st_rec, _ = rev(1.50)            # recovered!
    w.short.publish(2, None)
    w.pending = (2, Drive(view='pan', keys=['w'], keys_ms=550))
    step(2.20, 98, 2); step(2.80, 98, 2); st_clean, desc_clean = rev(2.80)

    assert st_blk1['interval_blocked_controls'] == ['mouse_left']
    assert st_blk2['interval_blocked_controls'] == ['mouse_left']
    assert 'interval_blocked_controls' not in st_rec and 'interval_blocked_controls' not in st_clean
    assert st_clean['withheld_states'][0]['controls'] == ['mouse_left']  # diagnostic history preserved
    rows = {r['interval']: r for r in _extract_interval_changes(desc_clean)}
    assert rows['1000->1250'].get('withheld') is True and rows['1250->1400'].get('withheld') is True
    assert 'withheld' not in rows['1400->1500'] and 'withheld' not in rows['1500->2800']

    # 2) Real CooperativePlay withheld during player conflict, then cleared on next solo short step.
    wc, _, player = _shared_writer()
    hc = ObservationHistory(NS(live_image=lambda f: ('probe', '', '')))
    hc.observe(NS(seq=100, captured=1.0, pixels=pix), wc.review_snapshot(1.0), None, [])
    player.add('s')  # conflicts with 'w'
    wc.pending = (1, Drive(view='pan', keys=['w'], keys_ms=400))
    _push(wc, 1100, 110, 1); _push(wc, 1520, 152, 1)
    st_coop = wc.review_snapshot(1.52)
    hc.observe(NS(seq=152, captured=1.52, pixels=pix), st_coop, None, [])
    assert st_coop['withheld']['events'] and hc._intervals[-1]['withheld'] is True

    player.clear()  # player release occurs during 152->205: no withholding, release still sets player_assisted
    wc.pending = (2, Drive(view='pan', keys=['w'], keys_ms=400))
    _push(wc, 1600, 160, 2); _push(wc, 2050, 205, 2)
    hc.observe(NS(seq=205, captured=2.05, pixels=pix), wc.review_snapshot(2.05), None, [])
    wc.pending = (3, Drive(view='pan', keys=['w'], keys_ms=400))
    _push(wc, 2150, 215, 3); _push(wc, 2600, 260, 3)
    st_solo = wc.review_snapshot(2.60)
    hc.observe(NS(seq=260, captured=2.60, pixels=pix), st_solo, None, [])
    coop_rows = {r['interval']: r for r in _extract_interval_changes(hc.describe(NS(seq=260, captured=2.60, pixels=pix), st_solo, []))}
    assert coop_rows['100->152'].get('withheld') is True and coop_rows['100->152'].get('player_assisted') is True
    assert 'withheld' not in coop_rows['152->205']
    assert 'withheld' not in coop_rows['205->260'] and 'player_assisted' not in coop_rows['205->260']
