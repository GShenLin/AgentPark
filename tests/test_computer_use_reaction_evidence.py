from threading import Event
from types import SimpleNamespace
import json
import pytest

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.drive_feedback import ReactionEvidence, SETTLED_WINDOW_SEC
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_advisory import Strategy, finish_request
from tests.test_computer_use_live_cadence import scheduler_fixture


def frame(at, fill, *, seq=None, revision=1):
    levels = ((0, fill),) if fill is not None else ()
    return SimpleNamespace(seq=seq, revision=revision, captured=at, match=SimpleNamespace(cue_levels=levels))


def meter(x=0, *, confirmations=3, control='r', **kw):
    return ColorCue(region=dict(x=x, y=0, width=85, height=12), hue=0,
                    pattern='left_bar', below=.3, control=control, confirmations=confirmations, **kw)


def test_observe_before_and_after_finished_response_only():
    history = ReactionEvidence()
    event = dict(state='active', presses={'r': 1})
    cues = [meter()]
    history.begin(event, cues, frame(3., .2))
    history.observe(cues, frame(3.1, .4))
    event['state'] = 'finished'
    history.observe(cues, frame(3.3, .6))
    history.observe(cues, frame(3.4, .99))
    assert 'observed_bars' not in event
    history.observe(cues, frame(3.5, .55))
    assert event['observed_bars'] == {0: dict(before=.2, after=.6, at_ms=500)}
    assert 'settled_bars' not in event
    assert history.event is event
    # Bounded follow-up closes cleanly after SETTLED_WINDOW_SEC without attaching noise.
    for t in (3.9, 4.3, 4.7, 3.3 + SETTLED_WINDOW_SEC + 0.05):
        history.observe(cues, frame(t, .6))
    assert history.event is None
    assert 'settled_bars' not in event


def test_review_distinguishes_two_bars_even_when_color_and_direction_are_identical():
    writer, _, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=[], cues=[meter(), meter(50)])
    tick(1.)
    tick(1.1, cue=1)
    event = writer.review_snapshot()['recent_reactions'][0]
    assert event['region'] == (50, 0, 85, 12)
    assert event['cue_index'] == 1
    assert event['threshold'] == .3
    assert event['trigger'] == ('left_bar', 'below', 0)


@pytest.mark.parametrize('loss', ['clear', 'hidden', 'moved', 'cancelled', 'no_input', 'zero', 'new_cue'])
def test_never_attach_unrelated_bar_to_event(loss):
    history = ReactionEvidence()
    event = dict(state='finished', presses={'r': 1})
    cues = [meter()]
    history.begin(event, cues, frame(3., .2))
    history.observe(cues, frame(3.2, .5))
    if loss == 'clear':
        history.clear()
    elif loss in ('hidden', 'zero'):
        history.observe(cues, frame(3.3, None if loss == 'hidden' else 0.))
    elif loss == 'moved':
        history.observe([meter(2)], frame(3.3, .6))
    elif loss == 'cancelled':
        event['state'] = 'cancelled'
    elif loss == 'no_input':
        event['presses'] = {}
    else:
        history.begin(dict(state='active', presses={}), cues, frame(3.3, .2))
    for at in (3.4, 3.5, 3.6):
        history.observe(cues, frame(at, .7))
    assert 'observed_bars' not in event
    assert 'settled_bars' not in event


def _r166_fixture():
    """Replay harness matching real r166 timing without any game-specific logic."""
    clock, edges = [63.0], []
    area = Box(x=0, y=0, width=1280, height=720)
    controls = ['w', 'a', 's', 'd', 'shift', 'r', 'mouse_left', 'mouse_right']
    device = SimpleNamespace(verify_reflex=lambda *args: True, check=lambda: None,
                             reflex_edge=lambda k, down: edges.append((round(clock[0] * 1000), k, down)))
    scope = SimpleNamespace(max_ms=None, area=area, controls=controls)
    inputs = SimpleNamespace(dispatched=lambda *args: None)
    from src.computer_use.realtime.drive import DriveScheduler
    writer = DriveScheduler(device, inputs, 0., scope, clock=lambda: clock[0])

    dummy_rise = lambda ctrl: dict(region=dict(x=440, y=115, width=430, height=235), hue=0,
                                   pattern='horizontal', rise=0.045, control=ctrl)
    bar_cue = dict(
        region=dict(x=128, y=623, width=185, height=12), hue=0, pattern='left_bar',
        below=0.38, confirmations=3, control='s', hold_ms=258, cooldown_ms=1000,
        follow_up=[
            dict(control='shift', at_ms=10, duration_ms=83),
            dict(control='r', at_ms=415, duration_ms=257),
        ],
    )
    cues = [dummy_rise('d'), dummy_rise('shift'), dummy_rise('s'), bar_cue]
    base_chunk = dict(
        steps=[
            dict(control='mouse_right', at_ms=0, duration_ms=355),
            dict(control='mouse_left', at_ms=358, duration_ms=63),
        ],
        repeat=True, repeat_from_ms=0, interval_ms=900,
    )

    def step(now_ms: int, *, seq: int, captured_ms: int | None = None, generation: int = 19,
             bar_level: float | None = 0.098, cue: int | None = None, cues_override=None, revision: int = 1):
        clock[0] = now_ms / 1000.0
        cap = (now_ms if captured_ms is None else captured_ms) / 1000.0
        levels = ((3, bar_level),) if bar_level is not None else ()
        match = DriveMatch(
            score=1., x=0, y=0, scale=1., anchor_score=1., generation=generation,
            offset=None, status_revision=0, cue_levels=levels, response_levels=levels,
            cue_edges=(CueEdge(cue),) if cue is not None else (),
        )
        signal = Signal(revision=revision, seq=seq, captured=cap, arrived=cap,
                        since=63.0, streak=2, match=match, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)

    return writer, edges, cues, base_chunk, step, clock


def test_r166_replay_surfaces_pending_step_initial_and_settled_feedback_without_blocking_repeat():
    writer, edges, cues, base_chunk, step, clock = _r166_fixture()
    p19 = Drive(view='pan', keys=[], cues=cues, chunk=base_chunk)
    writer.pending = 19, p19
    step(63145, seq=3436, bar_level=0.4022)

    # f3440: cue 3 triggers (captured 63235ms, processed 63277ms -> age 42ms).
    step(63277, seq=3440, captured_ms=63235, bar_level=0.098, cue=3)
    step(63287, seq=3441, captured_ms=63261, bar_level=0.098)
    step(63370, seq=3446, captured_ms=63345, bar_level=0.098)
    step(63535, seq=3456, captured_ms=63510, bar_level=0.098)

    # f3465 at 63660ms: in-flight review snapshot BEFORE final step 'r' presses at 63693ms.
    step(63660, seq=3465, captured_ms=63660, bar_level=0.098)
    mid_snap = writer.review_snapshot(63.660)
    assert mid_snap['active_reaction']['frame'] == 3440
    assert mid_snap['active_reaction']['control'] == 's'
    assert mid_snap['active_reaction']['pending_controls'] == [dict(control='r', in_ms=32)]
    assert [a['control'] for a in mid_snap['recent_reactions'][-1]['action_order']] == ['s', 'shift']
    assert mid_snap['recent_reactions'][-1]['observed_bars'] == {}

    # 63693ms: 'r' presses; 63950ms: 'r' releases and reaction finishes.
    step(63693, seq=3467, captured_ms=63677, bar_level=0.098)
    step(63950, seq=3480, captured_ms=63930, bar_level=0.098)
    assert writer.chunks.cue_events[0]['state'] == 'finished'

    # Initial 3-frame confirmation completes at f3482 (63962ms, +727ms from trigger): 0.098 -> 0.098.
    step(63954, seq=3481, captured_ms=63945, bar_level=0.098)
    step(63958, seq=3481, captured_ms=63954, bar_level=0.098)  # same seq skipped by DriveScheduler
    step(63960, seq=34811, captured_ms=63956, bar_level=0.098)
    step(63962, seq=3482, captured_ms=63962, bar_level=0.098)
    init_snap = writer.review_snapshot(63.962)
    init_ev = init_snap['recent_reactions'][-1]
    assert init_ev['observed_bars'] == {3: dict(before=0.098, after=0.098, at_ms=727)}
    assert 'settled_bars' not in init_ev
    assert [a['control'] for a in init_ev['action_order']] == ['s', 'shift', 'r']
    assert init_ev['finished_at_ms'] == 715

    # 64046ms: base chunk resumes and presses mouse_right BEFORE bar rises at f3488.
    step(64046, seq=3486, captured_ms=64045, bar_level=0.098)
    assert any(t == 64046 and k == 'mouse_right' and down for t, k, down in edges)

    # f3488..f3490 (64095ms..64140ms): same bar settles at 0.3152 across 3 consecutive frames.
    step(64095, seq=3488, captured_ms=64095, bar_level=0.3152)
    step(64112, seq=3489, captured_ms=64112, bar_level=0.3152)
    assert 'settled_bars' not in writer.chunks.cue_events[0]
    step(64140, seq=3490, captured_ms=64140, bar_level=0.3152)

    settled_snap = writer.review_snapshot(64.140)
    ev = settled_snap['recent_reactions'][-1]
    assert ev['observed_bars'] == {3: dict(before=0.098, after=0.098, at_ms=727)}
    settled = ev['settled_bars'][3]
    assert settled['before'] == 0.098
    assert settled['initial_after'] == 0.098
    assert settled['initial_at_ms'] == 727
    assert settled['initial_frame'] == 3482
    assert settled['after'] == 0.3152
    assert settled['delta'] == 0.2172
    assert settled['onset_frame'] == 3488
    assert settled['frame'] == 3490
    assert settled['onset_at_ms'] == 860
    assert settled['at_ms'] == 905
    assert settled['after_finish_ms'] == 190
    assert settled['confirmations'] == 3
    assert settled['window_ms'] == round(SETTLED_WINDOW_SEC * 1000)
    assert settled['source'] == dict(cue_index=3, region=(128, 623, 185, 12), hue=0, pattern='left_bar')
    assert settled['relation'] == 'post_action_observation'
    assert settled['intervening_presses'] == [dict(control='mouse_right', at_ms=811, source='base')]

    # Retrospective stats carry the exact same sourced initial + settled feedback.
    stats_ev = writer.stats()['cue_events'][0]
    assert stats_ev['observed_bars'] == ev['observed_bars']
    assert stats_ev['settled_bars'] == ev['settled_bars']
    assert stats_ev['action_order'] == ev['action_order']

    # Later timed_guard (64811ms) and P20 repeating 'r' at 65708ms are NOT blocked and do NOT mutate P19 evidence.
    guard = ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=243)], preempt_movement=True)
    assert writer.chunks.trigger_reflex(guard, 'timed_guard', 64.811, cooldown_ms=0)
    step(64811, seq=3511, captured_ms=64794, bar_level=0.3152)
    p20 = Drive(view='pan', keys=[], cues=cues, chunk=dict(steps=[dict(control='r', at_ms=0, duration_ms=83)]))
    writer.pending = 20, p20
    step(65708, seq=3566, captured_ms=65708, generation=20, bar_level=0.3152)
    assert any(t == 65708 and k == 'r' and down for t, k, down in edges)
    assert writer.stats()['cue_events'][0]['settled_bars'][3]['after'] == 0.3152


def test_gradual_ramp_waits_for_settled_plateau_and_delivers_advisor_update():
    history = ReactionEvidence()
    event = dict(frame=100, control='r', state='finished', presses={'r': 1})
    cues = [meter(confirmations=3)]
    history.begin(event, cues, frame(1.0, 0.10, seq=100))
    for i, t in enumerate((1.10, 1.12, 1.14), start=101):
        history.observe(cues, frame(t, 0.10, seq=i))
    assert event['observed_bars'] == {0: dict(before=0.10, after=0.10, at_ms=140)}
    # Gradual ramp 0.18 -> 0.25 -> 0.32 -> 0.32 -> 0.32 must settle at 0.32, not intermediate values.
    for i, (t, val) in enumerate([(1.20, 0.18), (1.24, 0.25), (1.28, 0.32), (1.32, 0.32)], start=104):
        history.observe(cues, frame(t, val, seq=i))
        assert 'settled_bars' not in event
    history.observe(cues, frame(1.36, 0.32, seq=108))
    settled = event['settled_bars'][0]
    assert settled['after'] == 0.32
    assert settled['onset_frame'] == 106
    assert settled['frame'] == 108
    assert settled['intervening_presses'] == []
    assert settled['relation'] == 'post_action_observation'
    assert history.event is None

    # Tactical advisor sees initial update and then the settled update as distinct deltas.
    client = Strategy()
    advisor = ParallelAdvisor(client, share_image=True, progress=ProgressLedger(30))
    advisor.consult(scope=(0, 1), goal='evaluate', steering=[], trace=['a'],
                    images=[('frame', 'image/jpeg', 'data')], cancel=Event(), live=True)
    finish_request(advisor)
    base = dict(frame=100, state='finished', presses={'r': 1}, observed_bars={0: dict(before=0.10, after=0.10, at_ms=140)})
    with_settled = dict(base, settled_bars={0: settled})
    for payload, expected in [(base, [base]), (with_settled, [with_settled]), (with_settled, [])]:
        advisor.consult(scope=(0, 1), live=True, goal='evaluate', steering=[], trace=[], cancel=Event(),
                        images=[('frame', 'image/jpeg', 'abc')], controls=['r'], measuring=True,
                        sensors=dict(recent_reactions=[payload]))
        finish_request(advisor)
        assert json.loads(client.calls[-1]['prompt_text'])['sensors']['reaction_updates'] == json.loads(json.dumps(expected))
    advisor.close()


@pytest.mark.parametrize('confirmations,sequence', [
    (1, [0.50, 0.10, 0.10]),          # single-frame spike even with confirmations=1
    (3, [0.50, 0.10, 0.10, 0.10]),    # single-frame spike with confirmations=3
    (3, [0.45, 0.20, 0.60, 0.15]),    # unstable oscillation
    (3, [0.11, 0.11, 0.11]),          # below SETTLED_MIN_DELTA noise
])
def test_transient_spike_or_oscillation_never_counts_as_settled(confirmations, sequence):
    history = ReactionEvidence()
    event = dict(state='finished', presses={'r': 1})
    cues = [meter(confirmations=confirmations)]
    history.begin(event, cues, frame(1.0, 0.10, seq=1))
    t = 1.10
    for i in range(confirmations):
        history.observe(cues, frame(t + i * 0.02, 0.10, seq=2 + i))
    assert event['observed_bars'][0]['after'] == 0.10
    t = 1.25
    for i, val in enumerate(sequence):
        history.observe(cues, frame(t + i * 0.02, val, seq=10 + i))
    assert 'settled_bars' not in event


@pytest.mark.parametrize('boundary', [
    'occlusion',
    'zero_unanchored',
    'sensor_moved',
    'sensor_removed',
    'focus_suspend',
    'frame_gap',
    'revision_change',
    'interrupted_event',
    'new_non_cue_reflex',
    'new_cue_reaction',
    'window_expired',
])
def test_followup_never_attributes_across_invalid_boundaries(boundary):
    writer, _, cues, _, step, _ = _r166_fixture()
    writer.pending = 19, Drive(view='pan', keys=[], cues=cues)
    step(63145, seq=3436, bar_level=0.4022)
    step(63277, seq=3440, captured_ms=63235, bar_level=0.098, cue=3)
    step(63693, seq=3467, captured_ms=63677, bar_level=0.098)
    step(63950, seq=3480, captured_ms=63930, bar_level=0.098)
    step(63954, seq=3481, captured_ms=63945, bar_level=0.098)
    step(63958, seq=34811, captured_ms=63954, bar_level=0.098)
    step(63962, seq=3482, captured_ms=63962, bar_level=0.098)
    event = writer.chunks.cue_events[0]
    assert event['observed_bars'][3]['after'] == 0.098

    if boundary == 'occlusion':
        step(64010, seq=3484, captured_ms=64010, bar_level=None)
    elif boundary == 'zero_unanchored':
        step(64010, seq=3484, captured_ms=64010, bar_level=0.0)
    elif boundary == 'sensor_moved':
        moved = [*cues[:3], dict(cues[3], region=dict(x=130, y=623, width=185, height=12))]
        writer.pending = 20, Drive(view='pan', keys=[], cues=moved)
        step(64010, seq=3484, captured_ms=64010, generation=20, bar_level=0.3152)
    elif boundary == 'sensor_removed':
        writer.pending = 20, Drive(view='pan', keys=[], cues=cues[:3])
        step(64010, seq=3484, captured_ms=64010, generation=20, bar_level=0.3152)
    elif boundary == 'focus_suspend':
        # Even a brief focus loss with no keys held must invalidate follow-up attribution.
        assert not writer.down
        writer.suspend(64.000)
    elif boundary == 'frame_gap':
        # Direct capture discontinuity > MAX_OBSERVATION_GAP_SEC clears follow-up.
        writer.chunks.evidence.observe(writer.drive.cues, frame(64.600, 0.3152, seq=3485))
    elif boundary == 'revision_change':
        writer.chunks.evidence.observe(writer.drive.cues, frame(64.010, 0.3152, seq=3484, revision=2))
    elif boundary == 'interrupted_event':
        event['state'] = 'interrupted'
    elif boundary == 'new_non_cue_reflex':
        guard = ActionChunk(steps=[ChunkAction(control='mouse_right', duration_ms=120)], preempt_movement=True)
        assert writer.chunks.trigger_reflex(guard, 'timed_guard', 64.010, cooldown_ms=0)
    elif boundary == 'new_cue_reaction':
        step(64010, seq=3484, captured_ms=64010, bar_level=0.098, cue=0)
    elif boundary == 'window_expired':
        for i, ms in enumerate((64300, 64600, 64900, 65200, 65500), start=3484):
            step(ms, seq=i, captured_ms=ms, bar_level=0.098)

    gen = 20 if boundary in ('sensor_moved', 'sensor_removed') else 19
    start_ms = 65560 if boundary == 'window_expired' else 64095
    for idx in range(4):
        ms = start_ms + idx * 20
        step(ms, seq=3600 + idx, captured_ms=ms, generation=gen, bar_level=0.3152)

    assert 'settled_bars' not in event


def test_retry_below_semantics_preserved_when_settled_change_stays_below_threshold():
    writer, edges, tick = scheduler_fixture()
    cue = dict(region=Box(x=0, y=0, width=24, height=24), hue=120, control='d',
               below=.5, pattern='left_bar', retry_below=1, cooldown_ms=420, confirmations=2, hold_ms=100)
    writer.pending = 1, Drive(view='pan', keys=[], cues=[cue])
    tick(1.)

    def obs(t, level, trigger=False):
        readings = ((0, level),)
        tick(t, 0 if trigger else None, levels=readings, bars=readings)

    obs(1.10, .10, True)
    obs(1.21, .10)
    obs(1.25, .10)
    obs(1.28, .10)
    first = writer.chunks.cue_events[0]
    assert first['observed_bars'][0]['after'] == .10

    # Bar settles higher (0.31) before cooldown ends, but remains below 0.5 threshold.
    obs(1.36, .31)
    obs(1.40, .31)
    assert first['settled_bars'][0]['after'] == .31
    assert first['observed_bars'][0]['after'] == .10

    # After cooldown (1.52s), retry_below still fires because bar remains below 0.5.
    obs(1.53, .31)
    assert edges == [('d', True), ('d', False), ('d', True)]
    assert writer.chunks.cue_events[-1]['attempt'] == 2
