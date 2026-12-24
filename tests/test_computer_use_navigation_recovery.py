"""Closed-loop tests for revisited barriers and a fresh, stationary side view."""
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.realtime.camera_servo import CombatTelemetryAnalyzer
from src.computer_use.realtime.directions import Directions, STANDARD
from src.computer_use.realtime.drive_vision import DriveDetector
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_live_cadence import scheduler_fixture


def texture(seed):
    return np.random.default_rng(seed).integers(0, 255, (54, 96), dtype=np.uint8)


def observe(history, n, view, *, stop=None, keys=('w',), **kwargs):
    frame = NS(seq=n * 10, captured=float(n), pixels=view)
    events = [] if stop is None else [
        dict(policy=stop, frame=frame.seq - 1, keys=list(keys), state='stopped', presses={})]
    state = dict(view='pan', held=[], dispatched=list(keys), relative_counts=(0, 0),
                 stillness_updates=events, movement_ms=[(k, 0, 500) for k in keys])
    state.update(kwargs)
    return history.observe(frame, state, None, [])


def history():
    return ObservationHistory(NS(live_image=lambda f: ('viewport', 'image/jpeg', str(f.seq))))


@pytest.mark.parametrize('tracking', [True, False])
def test_first_confirmed_travel_stop_shows_approach_without_assuming_a_loop(tracking):
    h = history()
    observe(h, 1, texture(1), travel='requested', tracking=tracking)
    observe(h, 2, texture(2), keys=(), dispatched=['move_relative'], relative_counts=(100, 0))
    obs = observe(h, 3, texture(3), stop=7, tracking=tracking, travel='stopped_on_stillness')
    assert 'regain clearance' in h.recovery.guidance
    assert 'Navigation loop' not in h.recovery.guidance and not h.recovery.retries
    assert [i[2] for i in obs.images] == ['10', '20', '30']
    observe(h, 4, texture(4), travel='requested', tracking=tracking)
    assert not h.recovery.guidance


def test_first_stop_does_not_duplicate_comparison_or_infer_unreported_travel():
    h = history()
    observe(h, 1, texture(1), travel='requested')
    obs = observe(h, 2, texture(2), stop=1, travel='stopped_on_stillness')
    assert [i[2] for i in obs.images] == ['10', '20']
    observe(h, 3, texture(3), stop=2, travel='stopped_on_stillness', dispatched=[])
    assert not h.recovery.guidance and h.recovery.reference is None


def revisit():
    h = history()
    observe(h, 1, texture(1))
    observe(h, 2, texture(2), stop=1)
    for i in range(3, 11):
        observe(h, i, texture(i), keys=(), dispatched=['move_relative'], relative_counts=(100, 0))
    return h


def choice(key='w', **kwargs):
    args = dict(view='pan', keys=[key], travel=True, aim_x=96)
    args.update(kwargs)
    return Decision(kind='drive', summary='advance', drive=args)


def inspect(h, decision, rev=2080, directions=STANDARD):
    return h.recovery.inspection_yaw(decision, decision.drive,
                                     dict(counts_per_revolution=rev), directions=directions, width=192)


def test_revisit_survives_turns_and_preserves_the_approach_and_comparison_pair():
    h = revisit()
    view = texture(2)
    view[18:51, 28:68] = 0
    obs = observe(h, 11, view, stop=11)
    assert not h.blocked_keys
    assert 'w x2' in h.recovery.guidance and '2 distinct policies' in h.recovery.guidance
    assert [i[2] for i in obs.images] == ['10', '100', '110']
    assert 'historical' in obs.images[0][0] and 'current' in obs.images[-1][0]
    assert inspect(h, choice()) == 1156
    observe(h, 12, texture(12), stillness_updates=[dict(
        policy=12, frame=119, keys=['w'], state='stopped', presses={}, inspection=True, yaw=1156)])
    assert 'side inspection' in h.recovery.guidance
    observe(h, 13, view, stop=13)
    assert 'w x3' in h.recovery.guidance
    assert not inspect(h, choice())
    observe(h, 14, texture(14))
    observe(h, 15, texture(15))
    observe(h, 16, view, stop=16)
    assert not h.recovery.guidance


@pytest.mark.parametrize('state', [
    dict(player_assisted=True), dict(interrupted_policy={'reason': 'paused'}),
    dict(interval_blocked_controls=['w']), dict(combat_active=True), dict(gauge_triggered=True),
    dict(tracking=True), dict(player_actions={'actions': []}, player_assisted=True),
])
def test_discontinuity_forgets_repeated_view(state):
    h = revisit()
    observe(h, 11, texture(2), stop=11, **state)
    observe(h, 12, texture(2), stop=12)
    assert not h.recovery.guidance and not inspect(h, choice())


def test_same_policy_unreported_and_distinct_scene_are_not_repeat_evidence():
    h = revisit()
    observe(h, 11, texture(2), stop=1)
    observe(h, 12, texture(2), stop=2, dispatched=[])
    observe(h, 13, texture(3), stop=3)
    assert not h.recovery.guidance
    observe(h, 14, np.zeros((54, 96), np.uint8), stop=4)
    assert not h.recovery.stops


def test_actor_chosen_timing_direction_and_detour_take_priority():
    h = revisit()
    observe(h, 11, texture(2), stop=11)
    for other in [choice('s'), choice(aim_x=None), choice(aim_x=70), choice(keys_ms=700),
                  choice(review_ms=500), choice(stillness_yaw=100), choice(observe_motion=True),
                  choice(on_stillness=dict(steps=[dict(control='d', duration_ms=200)]))]:
        assert not inspect(h, other)
    assert not inspect(h, choice(), rev=None)
    keys = Directions('i', 'k', 'j', 'l')
    assert not inspect(h, choice(), directions=keys)
    for n in (12, 13):
        observe(h, n, texture(2), stop=n, keys=('i',))
    assert inspect(h, choice('i'), directions=keys) == 1156


def test_view_after_a_stillness_turn_is_not_another_failed_direction():
    h = revisit()
    observe(h, 11, texture(2), stop=11, stillness_updates=[
        dict(frame=109, policy=11, keys=['w'], yaw=1156, inspection=True, state='stopped')])
    assert 'side inspection' in h.recovery.guidance and not h.recovery.retries
    assert len(h.recovery.stops) == 1


def test_observe_after_direction_change_in_finite_travel_unless_explicitly_earlier():
    # 12:04 recording, decision 564. At 500 ms the lateral leg has not started.
    chunk = dict(preempt_movement=True, steps=[
        dict(control='w', duration_ms=700),
        dict(control='d', at_ms=720, duration_ms=260),
        dict(control='w', at_ms=1020, duration_ms=700),
    ])
    assert choice(chunk=chunk).drive.review_delay_ms == 1240
    assert choice(chunk=chunk, review_ms=400).drive.review_delay_ms == 400
    assert choice(chunk=dict(chunk, repeat=True)).drive.review_delay_ms == 700
    assert choice(aim_x=None).drive.review_delay_ms == 500
    chunk['steps'][1]['control'] = 'mouse_left'
    assert choice(chunk=chunk).drive.review_delay_ms == 700


def test_dark_occluder_does_not_hide_a_translating_opening_or_a_later_real_stop():
    # Most flow vectors are zero on the dark surface. Only an opening and
    # its near edge move, then both become stationary against a wall.
    now = 0.
    telemetry = CombatTelemetryAnalyzer(clock=lambda: now)
    readings = []
    for i in range(46):
        now = i * .03
        image = np.full((108, 192, 3), 8, dtype=np.uint8)
        x = 108 + min(i, 24) * 2
        image[6:93, x:x+30] = 190
        image[6:93, x+9:x+12] = 25
        readings.append(telemetry.observe_frame(image, moving=True, motion_epoch=1))
    assert readings[20].sector_flow_px is not None
    assert not any(r.stuck for r in readings[:25])
    assert readings[-1].stuck


@pytest.mark.parametrize('change,damage', [(False, False), (True, False), (False, True)])
def test_real_detector_and_single_writer_require_another_stop_in_same_view(change, damage):
    h = revisit()
    observe(h, 11, texture(2), stop=11)
    decision = choice()
    yaw = inspect(h, decision)
    writer, edges, _ = scheduler_fixture()
    turns = []
    writer.device.relative = lambda dx, dy: turns.append((dx, dy))
    writer.scope.area = Box(x=0, y=0, width=192, height=108)
    writer.scope.controls.append('move_relative')
    def pixels(seed):
        return cv2.cvtColor(cv2.resize(texture(seed), (192, 108)), cv2.COLOR_GRAY2BGRA)
    ref = NS(rect=(0, 0, 192, 108), image_width=192, image_height=108,
             reference_image=cv2.imencode('.jpg', pixels(2))[1].tobytes(), pixels=pixels(2))
    scope = NS(area=writer.scope.area, anchor=None, threshold=.8, status_region=None)
    det = writer.detector = DriveDetector(ref, scope, clock=lambda: writer.clock())
    det.publish(1, det.prepare(ref, decision.drive, inspection_yaw=yaw))
    writer.pending = (1, decision.drive)
    interrupted = None
    for i in range(85):
        now = 1 + i * .02
        writer.clock = writer.feedback.clock = lambda: now
        match, _ = det.detect(pixels(3 if change else 2))
        signal = Signal(revision=1, seq=i+1, captured=now, arrived=now,
                        since=1., streak=2, match=match, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)
        if not writer.travel.stopped:
            assert not turns
        if damage and turns and interrupted is None:
            interrupted = len(turns)
            writer.visual.publish('damage', signal, 1, effect='entered_combat', urgent=True)
    assert edges == [('w', True), ('w', False)] and not writer.down
    assert len(writer.travel.interruptions) == 1
    assert bool(writer.travel.interruptions[0].get('inspection')) == (not change)
    if damage:
        assert interrupted == len(turns) == 1
    else:
        assert sum(dx for dx, _ in turns) == (0 if change else 520)
    assert not writer.awaiting_feedback_frame(now)
