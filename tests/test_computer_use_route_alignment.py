from dataclasses import replace
from time import perf_counter
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_prompt import LIVE_ACTOR_INSTRUCTIONS, runtime_prompt
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.fast_actor.route_alignment import align_route, suspend_open_loop_travel
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.drive_vision import PreparedTarget
from src.computer_use.realtime.policy import Box
from src.computer_use.realtime.route_samples import RouteSamples
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_live_cadence import scheduler_fixture


def _image(seed):
    return np.random.default_rng(seed).integers(0, 256, (120, 200, 3), dtype=np.uint8)


def _detector():
    return NS(area=Box(x=0, y=0, width=400, height=240), scale=.5,
              viewport=lambda pixels: pixels, route_samples=RouteSamples())


def _check(source, current, detector, drive, combat=False):
    decision = Decision(kind='drive', summary='visible passage', drive=drive)
    return align_route(source, current, detector, drive, decision, in_combat=combat)


def _track():
    return Drive(view='track', keys=['w'], travel=True,
                 target=Box(x=120, y=80, width=100, height=80))


def test_live_prompts_teach_connected_waypoint_handoff():
    for prompt in (LIVE_ACTOR_INSTRUCTIONS, runtime_prompt('', traversal=True, schema_hint='', schema_retries=0)):
        assert 'view="track"' in prompt and 'travel=true' in prompt
        assert 'prefer view="pan"' not in prompt


def test_reacquire_and_preserve_scale_after_delayed_decision():
    det = _detector()
    t = perf_counter()
    drive = _track()
    im = _image(11)
    first = Frame(1, t-.5, t-.5, im)
    for i in range(1, 6):
        matrix = cv2.getRotationMatrix2D((85, 60), 0, 1 + .04*i)
        matrix[0, 2] += 5*i
        pixels = cv2.warpAffine(im, matrix, (200, 120))
        det.route_samples.observe(i+1, t-.5+.1*i, pixels)
    last = Frame(6, t, t, pixels)
    result = _check(first, last, det, drive)
    assert result.expired(t+.1) is None
    assert result.expired(t+.2) == 'route_sample_expired'
    assert result.frame is last
    box = result.drive.target
    assert abs(box.x + box.width/2 - 220) < 2
    assert abs(box.width - 120) <= 2
    assert drive.target.x == 120
    patch = result.preserve_approach_scale(PreparedTarget(None, 0))
    assert patch.approach_scale == pytest.approx(1.2, abs=.03)
    # A missing segment cannot be filled by a visually similar end frame.
    assert _check(first, last, _detector(), drive).rejection == 'route_landmark_unconfirmed'


def test_blank_lost_or_missing_waypoint_cannot_seed_tracker():
    t = perf_counter()
    im = _image(2)
    blank = np.zeros_like(im)
    for a, b in ((im, blank), (blank, blank), (im, _image(22))):
        result = _check(Frame(1, t-.1, t-.1, a), Frame(2, t, t, b), _detector(), _track())
        assert result.rejection == 'route_landmark_unconfirmed'
    probe = _track().model_copy(update={'observe_motion': True})
    assert _check(Frame(1, t-.1, t-.1, blank), Frame(2, t, t, blank),
                  _detector(), probe).rejection == 'route_landmark_unconfirmed'
    assert _check(Frame(1, t, t, im), None, _detector(), _track()).rejection == 'route_sample_missing'


def test_view_relative_turn_rejected_on_changed_background_only():
    now = perf_counter()
    first = Frame(1, now-5, now-5, _image(1))
    latest = Frame(2, now, now, _image(2))
    det = _detector()
    drive = Drive(view='pan', keys=['w'], travel=True, aim_x=360)
    assert _check(first, latest, det, drive).rejection == 'route_view_changed'
    assert _check(first, replace(latest, pixels=first.pixels), det, drive).drive is drive
    assert _check(first, latest, det, drive, combat=True) is None
    for exempt in (Drive(view='pan', keys=[], aim_x=360),
                   Drive(view='pan', keys=['w'], travel=True, aim_x=200),
                   Drive(view='pan', keys=['w'], travel=True, turn_deg=70),
                   Drive(view='pan', keys=['w'], travel=True)):
        assert _check(first, latest, det, exempt) is None


def test_only_untracked_indefinite_travel_is_suspended():
    writer, edges, _ = scheduler_fixture()
    for drive in (_track(), Drive(view='pan', keys=['w'], travel=True, keys_ms=300),
                  Drive(view='pan', keys=['w'], travel=True, button='mouse_left')):
        writer.drive = drive
        assert not suspend_open_loop_travel(writer)
        assert not writer.travel.stopped
    writer.drive = Drive(view='pan', keys=['w'], travel=True)
    assert suspend_open_loop_travel(writer)
    assert writer.travel.stopped and not edges


def test_handoff_keeps_forward_held_and_only_writer_releases_unconfirmed_travel():
    writer, edges, tick = scheduler_fixture()
    forward = Drive(view='pan', keys=['w'], travel=True)
    for generation, policy in enumerate((forward, _track(), forward), 1):
        writer.pending = generation, policy
        tick(1 + generation * .1, generation=generation, offset=0.)
        assert edges == [('w', True)]
    assert suspend_open_loop_travel(writer)
    assert edges == [('w', True)]
    tick(1.32, generation=3)
    assert edges == [('w', True), ('w', False)]


def test_warming_a_local_session_precedes_sampling_and_publishing(monkeypatch):
    events = []
    def publish(gen, patch):
        events.append(('published', gen))
        engine.cancel.set()

    _, _, engine, detector, view, push = _live_harness(['w', 'move_relative'], publish)
    detector.area = view.scope.area
    detector.scale = 1.
    detector.tracker_cfg = NS(backend='auto')
    detector.route_samples = RouteSamples()
    detector.viewport = lambda im: im
    pixels = _image(9)[:64, :64].copy()
    t = perf_counter()
    push(1, t)
    engine.latest_frame = replace(engine.latest_frame, pixels=pixels)

    def warm(backend):
        events.append(('warm', backend))
        push(2, perf_counter())
        engine.latest_frame = replace(engine.latest_frame, pixels=pixels)

    def prepare(frame, drive, *, catalog):
        events.append(('prepare', frame.seq))
        return PreparedTarget(None, 0)

    monkeypatch.setattr('src.computer_use.fast_actor.live_session.warm_cached_tracker', warm)
    detector.prepare = prepare
    decision = Decision(kind='drive', summary='take passage', drive=Drive(
        view='track', keys=['w'], travel=True, target=Box(x=12, y=12, width=40, height=40)))
    plan = LivePlan(view, NS(decide_live=lambda **kwargs: decision), 'reach entrance', [],
                    budget=2, trace=[], hud=None)
    with pytest.raises(CancellationRequested):
        plan._review(engine, detector)
    assert events == [('warm', 'auto'), ('prepare', 2), ('published', 1)]


def test_live_review_reobserves_before_any_stale_pan_is_published():
    published = []
    writer, edges, engine, detector, view, push = _live_harness(
        ['w', 'move_relative'], lambda gen, patch: published.append(patch))
    detector.area = view.scope.area
    detector.viewport = lambda im: im
    prompts = []

    def decide_live(*, prompt_text, **kwargs):
        prompts.append(prompt_text)
        if len(prompts) == 1:
            push(2, perf_counter())
            engine.latest_frame = replace(engine.latest_frame, pixels=_image(20))
            return Decision(kind='drive', summary='old exit',
                            drive=Drive(view='pan', travel=True, keys=['w'], aim_x=50))
        return Decision(kind='blocked', summary='reviewed changed scene')

    plan = LivePlan(view, NS(decide_live=decide_live), 'reach entrance', [], budget=3, trace=[], hud=None)
    push(1, perf_counter())
    engine.latest_frame = replace(engine.latest_frame, pixels=_image(10))
    plan._review(engine, detector)
    assert len(prompts) == 2 and 'route_view_changed' in prompts[-1]
    assert writer.reviews_discarded == 1 and not published and not edges
    assert plan.expired_plans[0]['latest_frame'] == 2
