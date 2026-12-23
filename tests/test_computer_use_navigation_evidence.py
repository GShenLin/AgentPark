"""Regression cases for visual rechecks, obstacle alternatives and isolated menu taps."""
from contextlib import contextmanager
from threading import Event
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.fast_actor.navigation_evidence import local_detour_applies
from src.computer_use.realtime.directions import STANDARD
from tests.test_computer_use_actor_plans import Source, game, reflex, run_actor
from tests.test_computer_use_live import live
from tests.test_computer_use_live_cadence import scheduler_fixture


def history():
    return ObservationHistory(NS(live_image=lambda frame: ('viewport', '', '')))


def review(h, i, pixels, **extra):
    frame = NS(seq=i * 10, captured=float(i), pixels=pixels)
    event = dict(frame=frame.seq - 1, policy=i, keys=['w'], state='stopped', presses={})
    state = dict(view='pan', held=[], dispatched=['w'], relative_counts=(0, 0),
                 stillness_updates=[event])
    state.update(extra)
    h.observe(frame, state, None, [])
    return h.describe(frame, state, [])


def texture(i=0):
    return np.random.default_rng(i).integers(0, 255, (54, 96), dtype=np.uint8)


def detour(control='d', **options):
    return Decision(kind='drive', summary='take open side',
                    drive=dict(view='pan', keys=['w'], travel=True, **options),
                    if_obstructed=dict(steps=[dict(control=control, duration_ms=240)],
                                       preempt_movement=True))


def test_matched_background_and_two_actual_stops_allow_authored_detour_only():
    h = history()
    a, b = texture(), texture()
    b[18:51, 28:68] = 0
    review(h, 1, a)
    assert not h.blocked_keys
    assert 'Local repeated obstruction' in review(h, 2, b)
    latest = NS(pixels=a, captured=perf_counter())
    assert h.same_view(latest) and not h.same_view(NS(pixels=texture(2), captured=perf_counter()))
    assert not h.same_view(latest, menu_frame=NS(pixels=b))
    assert not h.same_view(NS(pixels=a, captured=perf_counter()-5))
    choice = detour()
    assert local_detour_applies(h.blocked_keys, choice, choice.drive, STANDARD)
    for other in [detour('w'), detour('e'), detour(turn_deg=45)]:
        assert not local_detour_applies(h.blocked_keys, other, other.drive, STANDARD)
    attempt = NS(current=NS(receipt=object(), captured=perf_counter()), directions=STANDARD)
    scope = NS(controls=['w', 'd'])
    drive, chosen = Attempt.resolve(attempt, choice, choice.drive, scope, None, None,
                                    local_obstruction=True)
    assert chosen and drive.chunk == choice.if_obstructed
    writer, edges, tick = scheduler_fixture()
    writer.pending = 1, drive
    tick(1.)
    assert edges == [('d', True)]
    tick(1.26)
    assert writer.down == {'w'}
    with pytest.raises(ComputerUseError, match='authorized'):
        Attempt.resolve(attempt, choice, choice.drive, NS(controls=['w']), None, None,
                        local_obstruction=True)


@pytest.mark.parametrize('extra', [
    dict(player_assisted=True), dict(relative_counts=(30, 0)),
    dict(interrupted_policy={'reason': 'paused'}), dict(dispatched=[]),
    dict(active_reaction={'reason': 'stillness'}), dict(stillness_updates=[]),
    dict(gauge_triggered=True, lowest_verified_fill=.5),
])
def test_no_local_alternate_after_discontinuity(extra):
    h = history()
    review(h, 1, texture())
    review(h, 2, texture(), **extra)
    assert not h.blocked_keys


def test_changed_scene_and_blank_transition_do_not_prove_obstruction():
    h = history()
    for i, pic in enumerate([texture(), texture(2), np.zeros((54, 96), np.uint8)] * 2, 1):
        review(h, i, pic)
        assert not h.blocked_keys


def test_menu_single_tap_is_scoped_and_separate_from_movement():
    props = live_tool(['escape', 'move_relative', 'mouse_left'])['parameters']['properties']
    assert props['menu_control']['enum'] == ['escape']
    assert 'menu_control' not in live_tool(['move_relative'])['parameters']['properties']
    args = dict(kind='drive', menu_control='escape', summary='return to play')
    with pytest.raises(ValueError, match='menu_control'):
        Decision(**args, drive=dict(view='pan', keys=['w'], travel=True))
    decision = Decision(**args)
    drive = decision.resolve([], [], [object()])
    assert not drive.travel and drive.keys == [] and not drive.cues
    assert drive.chunk_requires_unchanged and drive.chunk_wait_ms == 0
    with pytest.raises(ComputerUseError, match='authorized'):
        drive.authorize(NS(controls=['w']))
    writer, edges, tick = scheduler_fixture()
    writer.scope.controls.append('escape')
    writer.pending = 1, drive
    for t in (1., 1.12, 1.60, 3.):
        tick(t)
    assert edges == [('escape', True), ('escape', False)]


def test_live_menu_tap_reaches_device_once_then_observes(game):
    service, device = game
    calls = []

    def decide(**kwargs):
        calls.append(kwargs['prompt_text'])
        if len(calls) == 1:
            return Decision(kind='drive', menu_control='escape', summary='return to play')
        return Decision(kind='done', summary='reviewed')

    result = run_actor(service, NS(decide_live=decide), gameplay=live(service, controls=['escape', 'w']))
    assert result.status == 'completed' and len(calls) == 2
    assert device.events == [('escape', True), ('escape', False)]


def test_menu_disappears_during_remote_decision_no_tap_in_world(game, monkeypatch):
    service, device = game
    changed, shown = Event(), Event()

    class ClosingMenu(Source):
        @contextmanager
        def run(self, token):
            put = self.frames.put
            def render(frame):
                if changed.is_set():
                    frame.pixels[20:116, 32:160, :3] = 210
                    put(frame)
                    if frame.seq > first[0] + 5:
                        shown.set()
                else:
                    first[0] = frame.seq
                    put(frame)
            self.frames.put = render
            with super().run(token):
                yield

    first = [0]
    monkeypatch.setattr(reflex, 'WgcStream', ClosingMenu)

    def decide(**kwargs):
        if not changed.is_set():
            changed.set()
            assert shown.wait(2.)
            return Decision(kind='drive', menu_control='escape', summary='return to play')
        return Decision(kind='done', summary='already closed')

    result = run_actor(service, NS(decide_live=decide), gameplay=live(service, controls=['escape', 'w']))
    assert result.status == 'completed' and shown.is_set()
    assert not device.events
