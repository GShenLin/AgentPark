"""Unseen junctions using real JPEGs, visual registration and the live review path."""
import base64
from dataclasses import replace
from time import perf_counter
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.exploration import Exploration
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.drive_vision import PreparedTarget
from src.computer_use.realtime.policy import Box
from src.computer_use.realtime.route_samples import RouteSamples
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_combat_observation_live import _live_harness

SIZE = (480, 270)


def scene(seed):
    rng = np.random.default_rng(seed)
    # Distinct architecture and texture at every junction, never loaded from a game.
    pixels = rng.integers(10, 110, (*SIZE[::-1], 3), dtype=np.uint8)
    for _ in range(350):
        x, y = rng.integers([0, 0], SIZE).tolist()
        cv2.rectangle(pixels, (x, y), (x+9, y+7), (175, 180, 190), 1)
    return pixels


def shot(pixels):
    ok, data = cv2.imencode('.jpg', pixels)
    assert ok
    return 'view', 'image/jpeg', base64.b64encode(data).decode('ascii')


def exits(dx=0):
    return [Box(x=x+dx, y=100, width=72, height=64) for x in (70, 305)]


def interval(policy=1, move='w', stop=False, **changes):
    row = dict(move_ms={move: 400} if move else {}, dx=0, dy=0, same_background=stop,
               player_assisted=False, withheld=False, interrupted=None, stillness_reflex=[],
               active_stillness_reflex=False, stillness=[])
    if stop:
        row['stillness'].append(dict(policy=policy, keys=[move], state='stopped'))
    return dict(row, **changes)


def observe(memory, image, policy=1, combat=False, state=None, **changes):
    memory.observe(policy, interval(policy, **changes), image, combat=combat, state=state or {})


def begin(image, key='w'):
    memory = Exploration()
    choice = memory.choose(image, 1, exits(), SIZE, key)
    assert choice.index == 0 and not memory.stack
    memory.publish(1, choice)
    assert not memory.stack
    return memory


@pytest.mark.parametrize('seed,dx', [(81, -27), (4, 36), (57, 64), (190, -49)])
def test_no_preloaded_route_reproject_exits_and_explore_on_return(seed, dx):
    original = scene(seed)
    away = shot(scene(seed+1))
    image = shot(original)
    memory = begin(image, 'i')
    observe(memory, away, move='i')
    again = shot(cv2.warpAffine(original, np.float32([[1, 0, dx], [0, 1, 2]]), SIZE))
    observe(memory, again, policy=2, move='k')
    assert memory.current is memory.stack[0]
    assert memory.current.exits[0].returns == 1
    assert not memory.current.exits[0].stops
    assert memory.choose(again, 3, exits(dx), SIZE, 'i').index == 1
    assert memory.choose(again, 3, list(reversed(exits(dx))), SIZE, 'i').index == 0
    # An unrecognised new exit is never steered to by guessing.
    assert memory.choose(again, 3, exits(dx+80), SIZE, 'i') is None
    observe(memory, again, policy=3, move=None)
    assert memory.current.exits[0].returns == 1


def test_nested_dead_end_reminds_of_last_unexplored_fork_without_replaying():
    first, second, end = [shot(scene(i)) for i in range(3)]
    memory = begin(first)
    observe(memory, second)
    memory.publish(2, memory.choose(second, 3, exits(), SIZE, 'w'))
    observe(memory, end, policy=2)
    observe(memory, end, policy=3, stop=True)
    assert 'frame 3' in memory.hint and memory.reference[2] == second[2]
    assert not memory.current and all(not e.cost for j in memory.stack for e in j.exits)
    observe(memory, first, policy=4, move='s')
    choice = memory.choose(first, 5, exits(), SIZE, 'w')
    assert choice.index == 1
    memory.publish(5, choice)
    observe(memory, first, policy=5, stop=True)
    assert len(memory.stack) == 1
    assert memory.current.exits[1].stops == 1


def test_stillness_after_initial_ack_is_specific_to_active_branch():
    image = shot(scene(121))
    memory = begin(image)
    observe(memory, image, same_background=True)
    observe(memory, image, stillness=interval(policy=99, stop=True)['stillness'])
    assert memory.current.exits[0].stops == 0
    observe(memory, image, stop=True)
    observe(memory, image, stop=True)
    assert memory.current.exits[0].stops == 1
    assert memory.choose(image, 4, exits(), SIZE, 'w').index == 1


@pytest.mark.parametrize('boundary', [
    dict(combat=True), dict(withheld=True), dict(player_assisted=True), dict(interrupted='paused'),
    dict(state={'active_reaction': {'control': 'i'}}), dict(state={'gauge_triggered': True}),
])
def test_invalidation_does_not_teach_bad_exits(boundary):
    image = shot(scene(22))
    memory = begin(image)
    observe(memory, image, stop=True, **boundary)
    assert not memory.stack and memory.pending is None
    assert memory.choose(image, 3, exits(), SIZE, 'w') is None


def test_no_movement_no_branch_and_turn_alone_is_not_a_return():
    a, b = shot(scene(3)), shot(scene(7))
    memory = begin(a)
    observe(memory, a, move=None)
    assert not memory.stack
    observe(memory, a, policy=2, stop=True)
    assert not memory.stack
    memory = begin(a)
    observe(memory, a)
    observe(memory, b, dx=270, move=None)
    observe(memory, a, dx=-270, move=None)
    assert not memory.current.exits[0].cost


def test_options_only_for_plain_travel_and_disjoint_targets():
    for controls in (['w'], ['move_relative'], ['w', 'move_relative']):
        props = live_tool(controls)['parameters']['properties']
        assert ('alternate_exits' in props) == (len(controls) == 2)
    base = dict(kind='drive', summary='choose exit', alternate_exits=[exits()[1]])
    with pytest.raises(ValidationError):
        Decision(**base, drive=Drive(keys=['w'], view='pan', travel=True))
    with pytest.raises(ValidationError):
        Decision(**base, drive=Drive(keys=['w'], view='track', target=exits()[1], travel=True))
    with pytest.raises(ValidationError):
        Decision(**base, drive=Drive(keys=['w'], view='track', target=exits()[0], travel=True,
                                     button='mouse_left'))


def test_live_dispatch_redirects_only_to_newly_offered_landmark(monkeypatch):
    original = scene(777)
    memory = begin(shot(original))
    observe(memory, shot(scene(20)))
    shifted = cv2.warpAffine(original, np.float32([[1, 0, 30], [0, 1, 0]]), SIZE)
    observe(memory, shot(shifted), policy=2, move='s')
    targets = []
    _, _, engine, detector, view, push = _live_harness(
        ['w', 'move_relative'], lambda generation, patch: engine.cancel.set())
    detector.area = view.scope.area = Box(x=0, y=0, width=480, height=270)
    detector.scale = 1.
    detector.tracker_cfg = NS(backend='auto')
    detector.route_samples = RouteSamples()
    detector.viewport = lambda im: im
    view.live_image = lambda frame: shot(frame.pixels)
    monkeypatch.setattr('src.computer_use.fast_actor.live_session.warm_cached_tracker', lambda backend: None)

    def prepare(frame, drive, *, catalog):
        targets.append(drive.target)
        return PreparedTarget(None, 0)

    def decide_live(prompt_text, **kwargs):
        assert 'alternate_exits' in prompt_text and 'Projected exits' in prompt_text
        return Decision(kind='drive', summary='explore fork', alternate_exits=[exits(30)[1]],
                        drive=Drive(keys=['w'], view='track', travel=True, target=exits(30)[0]))

    detector.prepare = prepare
    plan = LivePlan(view, NS(decide_live=decide_live), 'find exit', [], budget=3, trace=[], hud=None)
    plan.observations.exploration = memory
    push(1, perf_counter())
    engine.latest_frame = replace(engine.latest_frame, pixels=shifted)
    with pytest.raises(CancellationRequested):
        plan._review(engine, detector)
    assert targets == [exits(30)[1]]
    assert engine.scheduler.pending[1].target == exits(30)[1]


def test_single_track_teaches_a_later_fork_and_cannot_redirect_on_its_own():
    memory = Exploration()
    original = scene(43)
    image = shot(original)
    frame = NS(seq=25, pixels=original)
    detector = NS(area=Box(x=0, y=0, width=480, height=270), viewport=lambda x: x)
    drive = Drive(view='track', travel=True, keys=['w'], target=exits()[0])
    solo = Decision(kind='drive', summary='probe', drive=drive)
    chosen, proposal = memory.plan(solo, drive, frame, image, detector, 'w')
    assert chosen is drive
    memory.publish(6, proposal)
    observe(memory, image, policy=6, stop=True)
    assert 'side passages' in memory.hint
    assert memory.plan(solo, drive, frame, image, detector, 'w')[0] is drive
    fork = Decision(kind='drive', summary='try alternatives', drive=drive, alternate_exits=[exits()[1]])
    chosen, proposal = memory.plan(fork, drive, frame, image, detector, 'w')
    assert chosen.target == exits()[1] and drive.target == exits()[0]
    assert len(memory.current.exits) == 1
    memory.publish(7, proposal)
    observe(memory, image, policy=7, same_background=True)
    assert len(memory.stack) == 1 and len(memory.current.exits) == 2
    assert memory.current.exits[0].stops == 1
    assert memory.current.departure is memory.current.exits[1]


def test_previous_forward_hold_in_the_same_interval_is_not_a_new_departure():
    image = shot(scene(914))
    memory = begin(image)
    travel = NS(policy=1, held_keys=(), held_since=None, last_end=10., stopped=False)
    writer = NS(travel=travel, generation=1, policy_started_at=10.)
    observe(memory, image, policy=memory.observed_policy(writer, 10.1))
    assert memory.pending and not memory.stack
    travel.held_keys, travel.held_since, travel.last_end = ('w',), 10.2, None
    observe(memory, image, policy=memory.observed_policy(writer, 10.15))
    assert memory.pending and not memory.stack
    observe(memory, image, policy=memory.observed_policy(writer, 10.3))
    assert len(memory.stack) == 1 and not memory.pending


@pytest.mark.parametrize('seed', range(12))
def test_growing_fork_reordered_candidates_and_camera_shift(seed):
    rng = np.random.default_rng(seed)
    original = scene(1000 + seed)
    image = shot(original)
    memory = Exploration()
    boxes = [Box(x=40 + 84*i, y=int(rng.integers(70, 140)), width=54, height=58)
             for i in range(5)]
    rng.shuffle(boxes)
    # Reveal additional exits without assuming that the model preserves their order.
    for n in range(1, 6):
        dx = int(rng.integers(-24, 25))
        moved = shot(cv2.warpAffine(original, np.float32([[1, 0, dx], [0, 1, 0]]), SIZE))
        if n > 1:
            observe(memory, moved, policy=n-1, move=None, dx=dx)
        order = rng.permutation(n).tolist()
        candidates = [boxes[i].model_copy(update={'x': boxes[i].x+dx}) for i in order]
        proposal = memory.choose(moved, n, candidates, SIZE, 'w')
        assert proposal is not None and order[proposal.index] == n-1
        memory.publish(n, proposal)
        observe(memory, moved, policy=n, stop=True)
        assert len(memory.stack) == 1 and len(memory.current.exits) == n
        assert all(e.stops == 1 for e in memory.current.exits)
