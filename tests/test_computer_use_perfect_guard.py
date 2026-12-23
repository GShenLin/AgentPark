"""Tests for precision-guard execution, retrigger, fallback, matching calibration, and timing convergence."""
from collections import Counter
from dataclasses import replace
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory, outcome
from src.computer_use.fast_actor.learning.recording import Edge
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.review import review_candidates, select_frames
from src.computer_use.fast_actor.learning.tactics import Choice, TacticalActor, TimingWindow
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.drive_dispatch import apply_controls
from src.computer_use.realtime.guard_timing import compatible_hold
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingExperiment, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, Move, MoveClock, Prefix, TimingResult
from src.computer_use.realtime.prefix_bank import PrefixBank
from src.computer_use.realtime.replay_kernel import fit, propose_timing
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.subject_tracks import Subject
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_move_clock import NOTE, PLAN, film, setup_guard, trained
from tests.test_computer_use_tactical_actor import Model, session
from tests.test_computer_use_teaching import footage


def test_timed_guard_retriggers_already_held_key_for_clean_rising_edge():
    writer, edges, _ = scheduler_fixture()
    writer.down.add('mouse_right')
    event = dict(frame=10, policy=1, reason='timed_guard', control='mouse_right', companion=None,
                 presses={}, state='active')
    plan = GuardPlan(control='mouse_right', hold_ms=140, earliest_ms=180, latest_ms=40, interrupt=True)
    writer.chunks.observed_response(plan.response(writer.directions), 'timed_guard', 1.0, event)
    signal = NS(seq=10, captured=1.0, match=NS(generation=1, resources=()))
    # First tick: releases held mouse_right so the game sees UP -> DOWN.
    assert apply_controls(writer, ['mouse_right'], None, None, 1.0, signal, lambda: False)
    assert 'mouse_right' not in writer.down
    assert ('mouse_right', False) in edges
    assert event['presses'] == {}
    # Next tick (8ms later): sends fresh key-down edge and records press.
    signal2 = NS(seq=11, captured=1.008, match=NS(generation=1, resources=()))
    assert apply_controls(writer, ['mouse_right'], None, None, 1.008, signal2, lambda: False)
    assert 'mouse_right' in writer.down
    assert ('mouse_right', True) in edges
    assert event['presses'] == {'mouse_right': 1}


def test_color_cue_rise_flash_retriggers_already_held_guard_key_and_preempts_below_heal():
    from src.computer_use.realtime.color_cues import ColorCue, CueEdge
    from src.computer_use.realtime.policy import Box

    writer, edges, _ = scheduler_fixture()
    heal_cue = ColorCue(
        region=Box(x=10, y=10, width=80, height=12), hue=0, pattern='left_bar', below=0.65,
        control='r', hold_ms=400, priority=11,
    )
    blue_flash = ColorCue(
        region=Box(x=20, y=20, width=100, height=100), hue=215, pattern='area', rise=0.01,
        control='mouse_right', hold_ms=260, priority=9,
    )
    sig_heal = NS(seq=100, captured=1.0, match=NS(generation=1, cue_levels=((0, 0.50),), resources=()))
    e_heal = writer.chunks.respond_to_cue(heal_cue, CueEdge(index=0), sig_heal, 1.0)
    assert e_heal['triggered'] is True

    # Simulate base combo already holding mouse_right when an incoming blue flash arrives mid-heal.
    writer.down.add('mouse_right')
    sig_flash = NS(seq=110, captured=1.1, match=NS(generation=1, cue_levels=((0, 0.50),), resources=()))
    e_flash = writer.chunks.respond_to_cue(blue_flash, CueEdge(index=1), sig_flash, 1.1)
    assert e_flash['triggered'] is True
    assert e_flash['state'] == 'active'
    assert 'mouse_right' in writer.chunks.reflex.retrigger

    # Tick 1: releases held mouse_right; Tick 2 (8ms later): emits fresh rising edge!
    assert apply_controls(writer, ['mouse_right'], None, None, 1.1, sig_flash, lambda: False)
    assert 'mouse_right' not in writer.down
    sig_flash2 = NS(seq=111, captured=1.108, match=NS(generation=1, cue_levels=(), resources=()))
    assert apply_controls(writer, ['mouse_right'], None, None, 1.108, sig_flash2, lambda: False)
    assert 'mouse_right' in writer.down
    assert e_flash['presses'] == {'mouse_right': 1}


def test_standby_guard_arms_at_0ms_on_combat_entry_and_persists_in_archive(tmp_path):
    from src.computer_use.fast_actor.learning.archive import Archive
    from src.computer_use.fast_actor.learning.strategy import Strategy

    plan = GuardPlan(
        control='mouse_right', earliest_ms=300, latest_ms=90, hold_ms=510, interrupt=True,
        fallback=GuardFallback(control='shift', companion='d', hold_ms=180),
    )
    arch = Archive(tmp_path / 'profile.json', 'app_guard')
    st = Strategy()
    st.default_guard = plan
    arch.save(st)

    restored = Strategy()
    arch.restore(restored)
    assert restored.default_guard == plan

    short = ShortHorizon(frozenset(), {'mouse_right', 'shift', 'd'}, None)
    short.standby_guard = restored.default_guard
    short.publish(1, None, allow_experiment=False)
    assert short.guard is None  # Dormant outside combat!

    short.entered(frame=50, measuring=True)
    assert short.guard == plan
    assert short.measured_guard is True
    assert short.allow_experiment is True



def test_guard_fallback_dispatches_when_primary_control_is_resource_locked():
    _, epoch, chunks, f, move = setup_guard()
    short = ShortHorizon(frozenset(), {'mouse_right', 'shift', 'd'}, None)
    plan = GuardPlan(
        control='mouse_right', earliest_ms=180, latest_ms=60, hold_ms=140, interrupt=True,
        fallback=GuardFallback(control='shift', companion='d', hold_ms=130),
    )
    short.publish(1, None, guard=plan)
    short.offer_contact(f, move, 1, 2.0, epoch)
    short.resource_blocks = frozenset({'mouse_right'})
    due = short.appointment.due
    short.select(NS(seq=20, captured=due, match=NS(generation=1)), epoch, chunks, due, 0.1)
    event = short.history[-1]
    assert event['state'] == 'active'
    assert event['used_fallback'] is True
    assert event['control'] == 'shift' and event['companion'] == 'd' and event['hold_ms'] == 130
    assert chunks.active_controls(due)[0] == {'shift', 'd'}


def test_guard_fallback_requires_authorization_and_respects_unavailable_fallback():
    short = ShortHorizon(frozenset(), {'mouse_right'}, None)
    plan = GuardPlan(
        control='mouse_right', earliest_ms=180, latest_ms=60, hold_ms=140,
        fallback=GuardFallback(control='shift', hold_ms=130),
    )
    with pytest.raises(ComputerUseError):
        short.publish(1, None, guard=plan)

    # Also verify live_tool restricts both control and companion on GuardPlan and GuardFallback.
    tool = live_tool(['mouse_right', 'shift', 'd'], learning=True)
    guard_schema = next(b for b in tool['parameters']['properties']['guard']['anyOf'] if 'properties' in b)
    assert guard_schema['properties']['control']['enum'] == ['mouse_right', 'shift', 'd']
    fb_props = next(b['properties'] for b in guard_schema['properties']['fallback']['anyOf'] if 'properties' in b)
    assert fb_props['control']['enum'] == ['mouse_right', 'shift', 'd']


def test_interrupt_preempts_already_pressed_earlier_timed_guard_for_combo_hit():
    _, epoch, chunks, f, move = setup_guard()
    short = ShortHorizon(frozenset(), {'mouse_right'}, None)
    plan = GuardPlan(control='mouse_right', earliest_ms=180, latest_ms=40, hold_ms=200, interrupt=True)
    short.publish(1, None, guard=plan)
    short.offer_contact(f, move, 1, 2.0, epoch)
    due1 = short.appointment.due
    short.select(NS(seq=20, captured=due1, match=NS(generation=1)), epoch, chunks, due1, 0.1)
    chunks.record_press('mouse_right', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    assert short.history[-1]['presses'] == {'mouse_right': 1}
    # Second combo hit arrives 80ms later while hit #1's guard hold is still active.
    f2 = replace(f, frame=22, ms=680, contact_ms=920)
    short.offer_contact(f2, move, 1, due1 + 0.01, epoch)
    due2 = short.appointment.due
    short.select(NS(seq=23, captured=due2, match=NS(generation=1)), epoch, chunks, due2, 0.1)
    assert short.history[-1]['state'] == 'active'
    assert short.history[-1]['preempted'] == 'timed_guard'
    assert short.history[0]['state'] == 'withdrawn'


def test_in_policy_tactical_refinement_updates_guard_while_stale_policy_does_not():
    model = Model()
    model.release.set()
    actor, episode, sample, epoch = session(model, NS(fast_note=None))
    short = episode.short
    original = GuardPlan(control='w', earliest_ms=300, latest_ms=100, hold_ms=600)
    short.publish(2, None, guard=original, allow_experiment=True)
    # Stale proposal from policy=1 must NOT override Main Actor's policy=2 guard.
    actor.tick(episode, replace(sample, policy=1), epoch, Event())
    actor.workers[0].join(2)
    actor.tick(episode, replace(sample, policy=1), epoch, Event())
    actor.apply(short, epoch, 2, 10)
    assert short.guard is original
    # Fresh proposal observed during policy=2 (e.g. triggered by new impact) DOES refine guard.
    now = monotonic()
    advisor = NS(fast_note=NS(source=3, text='shorten hold', ready=now, started=now, cancel=Event()))
    actor.advisor = advisor
    actor.tick(episode, replace(sample, policy=2, frame=12), epoch, Event())
    actor.workers[-1].join(2)
    actor.tick(episode, replace(sample, policy=2, frame=13), epoch, Event())
    actor.apply(short, epoch, 2, 14)
    assert short.guard.control == 'f' and short.guard.hold_ms == 180
    actor.close()


def test_timing_window_builds_fallback_guard():
    win = TimingWindow(binding=1, earliest_ms=200, latest_ms=50, hold_ms=130, interrupt=True,
                       fallback_binding=2, fallback_companion=3, fallback_hold_ms=120)
    plan = win.plan({1: ['combat', 'mouse_right'], 2: ['combat', 'shift'], 3: ['play', 'd']})
    assert plan.control == 'mouse_right'
    assert plan.fallback is not None
    assert plan.fallback.control == 'shift' and plan.fallback.companion == 'd' and plan.fallback.hold_ms == 120


def test_replay_kernel_fit_does_not_overfit_smooth_video_threshold():
    # Build smooth real-like video sequence with a distinctive motion burst before impact.
    base = np.linspace(40, 180, 100, dtype=np.float32).reshape(10, 10)
    rows = []
    for i in range(50):
        img = np.clip(base + (i % 5) * 2.0, 0, 255).astype(np.uint8)
        if 34 <= i <= 44:
            phase = (i - 34) * 18.0
            img = np.clip(base.T + np.roll(base, i - 34, axis=1) * 0.6 + phase, 0, 255).astype(np.uint8)
        views = np.stack([img, img]).tobytes().hex()
        rows.append([i * 40, i, [[1, views]]])
    res = fit(dict(frame=48, at_ms=1920, samples=rows))
    assert res['candidates']
    top = res['candidates'][0]
    # Threshold must stay strictly above background yet not be dragged into the 0.55+ dead zone.
    assert 0.05 < top['threshold'] <= 0.45


def test_prefix_bank_rejects_static_low_motion_patch():
    rng = np.random.default_rng(7)
    tpl_arr = rng.integers(0, 255, (8, 8, 4), dtype=np.uint8)
    tpl = Prefix(source='s', width=8, height=8, lead_ms=200, threshold=0.2, features=tpl_arr.tobytes().hex())
    bank = PrefixBank([tpl])
    # Static patch: channels 0..2 match template perfectly, but channel 3 (delta) has std < 4.
    view = np.full((28, 48, 4), 128, dtype=np.uint8)
    view[4:12, 4:12, :3] = tpl_arr[:, :, :3]
    view[4:12, 4:12, 3] = np.clip(128 + (tpl_arr[:, :, 3].astype(np.int16) - 128) // 60, 0, 255).astype(np.uint8)
    counts = Counter()
    hits = list(bank.proposals([view], counts))
    assert not hits and counts['low_motion'] >= 1


def test_outcome_allows_movement_released_on_guard_onset_and_bridges_impact_trial():
    _, _, _, _, move = setup_guard()
    impact_key = 'b' * 32
    f_imp = Forecast(None, 15, 600, 840, 0.7, 1.0, False, source='impact', subject=1, impact_key=impact_key)
    event = dict(frame=15, policy=1, reason='timed_guard', move=None, impact_key=impact_key,
                 control='f', companion=None, hold_ms=150, lead_ms=120, state='finished', presses={'f': 1})
    # Movement key 'w' held before guard, then released on the exact guard onset tick (ms=720).
    edges = (
        Edge(500, 1, 'w', True, 0, 0),
        Edge(720, 1, 'w', False, 0, 0),
        Edge(720, 1, 'f', True, 0, 0, 15),
    )
    clip = replace(film(4), forecasts=(f_imp,), trials=(event,), inputs=edges)
    motor = MotorMemory(moves=[move], serial=1)
    note = NOTE.model_copy(update=dict(move=1, outcome='perfect'))
    rows = motor.advance(clip, [note], fingerprint(clip))
    assert rows[0]['timing_result'] == 'perfect'
    assert len(move.trials) == 1 and move.trials[0].actual_ms == 120

    # A guard interrupted strictly AFTER contact (e.g. by a post-block stamina-low cue) still counts,
    # while an interruption releasing the guard BEFORE contact remains incomplete_dispatch.
    ev_int = dict(event, state='interrupted')
    post_edges = (*edges, Edge(860, 1, 'f', False, 0, 0))
    pre_edges = (*edges, Edge(800, 1, 'f', False, 0, 0))
    assert outcome(replace(clip, trials=(ev_int,), inputs=pre_edges), f_imp, NS(outcome='guard'), 840, NS(ms=600), move) == 'incomplete_dispatch'
    assert outcome(replace(clip, trials=(ev_int,), inputs=post_edges), f_imp, NS(outcome='guard'), 840, NS(ms=600), move) == 'guard'


def test_hold_compatibility_and_guard_to_perfect_tightening():
    assert compatible_hold(120, 180)
    assert compatible_hold(530, 650)
    assert not compatible_hold(120, 650)

    move = trained().moves[0]
    win = ResponseWindow(control='mouse_right', companion=None, hold_ms=180, earliest_ms=240, latest_ms=40)
    move.timing_experiments.append(TimingExperiment(key='c' * 32, response=win, lead_ms=115, finding='no_press', next_test='first_trial'))
    # Different short hold_ms (130 vs 180) still reuses the timing_experiment!
    plan = GuardPlan(control='mouse_right', hold_ms=130, earliest_ms=240, latest_ms=40)
    assert move.experiment(plan) == 115

    # After a normal 'guard' at actual_ms=160, next experiment probes closer to contact (< 160) to find perfect guard.
    move.trials.append(TimingResult(control='mouse_right', hold_ms=150, requested_ms=160, actual_ms=160, result='guard'))
    next_lead = move.experiment(plan)
    assert next_lead < 160

    # After a 'perfect' at 90ms, lock onto ~90ms!
    move.trials.append(TimingResult(control='mouse_right', hold_ms=130, requested_ms=90, actual_ms=90, result='perfect'))
    assert abs(move.experiment(plan) - 90) <= 10


def test_merge_and_prune_dead_moves_and_review_covers_non_damage_guards():
    motor = trained()
    motor.advance(film(5), [NOTE.model_copy(update=dict(name='dup'))], 'c2')
    assert len(motor.moves) == 2
    assert motor.merge(2, 1)
    assert len(motor.moves) == 1 and len(motor.moves[0].prefixes) == 2

    # Dead move with >=4 rejections and stale observation is pruned on next advance.
    dead = motor.moves[0].model_copy(update=dict(number=99, name='dead', rejected=5, last_observed=0, residuals=[], trials=[]))
    motor.moves.append(dead)
    motor.revision = 20
    motor._prune_dead()
    assert all(m.number != 99 for m in motor.moves)

    # Non-damage clip with 4 distinct-move pressed guards gets all 4 in review_candidates & dense frames.
    base_clip = footage()
    forecasts = tuple(Forecast(m, fr, fr * 100, fr * 100 + 140, 0.5, 1.0, False) for m, fr in [(1, 1), (2, 2), (3, 3), (4, 4)])
    trials = tuple(dict(reason='timed_guard', frame=fr, move=m, predicted_ms=fr * 100 + 140, control='f', presses={'f': 1})
                   for m, fr in [(1, 1), (2, 2), (3, 3), (4, 4)])
    clip = replace(base_clip, forecasts=forecasts, trials=trials)
    assert len(review_candidates(clip)) == 4
    selected_frames = {s.frame for s in select_frames(clip)}
    assert {1, 2, 3, 4} <= selected_frames


def test_imminent_guard_pauses_base_actions_without_stripping_idle_defense_and_records_bar_deltas():
    from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
    from src.computer_use.realtime.bar_state import BarReading
    from src.computer_use.realtime.drive import Drive

    writer, edges, tick = scheduler_fixture()
    short = ShortHorizon(frozenset(), {'mouse_right', 'mouse_left', 'w'}, lambda *a, **k: None)
    writer.short = short
    plan = GuardPlan(control='mouse_right', hold_ms=130, earliest_ms=200, latest_ms=60, interrupt=True)
    short.publish(1, None, guard=plan)
    # Base repeating loop includes mouse_right + mouse_left while moving forward.
    base_loop = ActionChunk(
        repeat=True,
        steps=[
            ChunkAction(control='mouse_right', at_ms=0, duration_ms=140),
            ChunkAction(control='mouse_left', at_ms=0, duration_ms=140),
            ChunkAction(control='w', at_ms=0, duration_ms=140),
        ],
    )
    writer.pending = 1, Drive(view='pan', keys=['w'], chunk=base_loop)
    tick(1.0, generation=1)
    # Without an imminent timed_guard, baseline Actor defense is NOT stripped from base loop.
    assert 'mouse_right' in writer.down
    assert 'mouse_left' in writer.down and 'w' in writer.down

    # Once a timed_guard is scheduled and imminent (within 320ms), base attacks also pause so character is clean.
    move = trained().moves[0]
    f = Forecast(1, 5, 1000, 1300, 0.8, 1.0, False)
    short.offer_contact(f, move, 1, 1.0, writer.control_epoch)
    assert short.imminent_guard(1.05)
    tick(1.05, generation=1)
    assert 'mouse_left' not in writer.down and 'mouse_right' not in writer.down

    # Verify per-trial HUD bar delta telemetry captures pre- and post-contact stamina/HP changes.
    due = short.appointment.due
    bar_before = (BarReading(0, (0, 0, 10, 5), 1.0, 'above'), BarReading(1, (0, 10, 10, 5), 0.85, 'above'))
    short.select(NS(seq=6, captured=due, match=NS(generation=1, resources=bar_before)),
                 writer.control_epoch, writer.chunks, due, 0.1)
    writer.chunks.record_press('mouse_right', origin=f'reflex:{writer.chunks.reflex.reason}', reflex=writer.chunks.reflex)
    bar_after = (BarReading(0, (0, 0, 10, 5), 1.0, 'above'), BarReading(1, (0, 10, 10, 5), 0.85, 'above'))
    short.observe_trial_bars(1500, bar_after)
    ev = short.history[-1]
    assert ev['bars_before'] == {0: 1.0, 1: 0.85}
    assert ev['bars_after'] == {0: 1.0, 1: 0.85}
    assert ev['bar_deltas'] == {0: 0.0, 1: 0.0}


def test_delegated_publish_preserves_armed_guard_and_interrupts_left_bar_recovery_tail():
    from src.computer_use.realtime.color_cues import ColorCue

    short = ShortHorizon(frozenset(), {'mouse_right', 'a', 'r'}, lambda *a, **k: None)
    plan = GuardPlan(control='mouse_right', hold_ms=130, earliest_ms=200, latest_ms=60, interrupt=True)
    short.publish(1, None, guard=plan, allow_experiment=True)
    # Next turn delegates (guard=None, allow_experiment=True): active guard MUST stay armed!
    short.publish(2, None, guard=None, allow_experiment=True)
    assert short.guard is plan and short.allow_experiment
    # Explicit defer (allow_experiment=False) disarms cleanly.
    short.publish(3, None, guard=None, allow_experiment=False)
    assert short.guard is None

    # A left_bar heal/retreat cue whose distinct controls have already fired yields to timed_guard.
    short.publish(4, None, guard=plan, allow_experiment=True)
    chunks = ChunkRunner()
    cue = ColorCue(region=dict(x=0, y=0, width=90, height=12), hue=0, below=0.65, pattern='left_bar',
                   control='a', hold_ms=200, follow_up=[dict(control='r', at_ms=220, duration_ms=100, count=3, every_ms=300)])
    ev = dict(frame=1, presses={'a': 1, 'r': 1}, state='active')
    chunks.trigger_reflex(cue.response(), 'cue:0:a:below:left_bar', 1.0, cooldown_ms=0, cue=cue, event=ev)
    epoch = Event()
    move = trained().moves[0]
    f = Forecast(1, 5, 1300, 1600, 0.8, 1.0, False)
    short.offer_contact(f, move, 4, 1.35, epoch)
    due = short.appointment.due
    short.select(NS(seq=10, captured=due, match=NS(generation=4)), epoch, chunks, due, 0.1)
    assert chunks.reflex.reason == 'timed_guard'
    assert ev['state'] == 'withdrawn'


def test_standby_cues_dormant_during_travel_and_arm_at_0ms_on_damage():
    from src.computer_use.fast_actor.learning.cue_memory import CueExample, standby_cues_from_examples
    from src.computer_use.realtime.color_cues import ColorCue
    from src.computer_use.realtime.drive_vision import DriveDetector
    import numpy as np

    red = ColorCue(region=dict(x=100, y=100, width=120, height=80), hue=0, rise=0.04, pattern='horizontal',
                   during_gauge=True, control='d', hold_ms=300, priority=12)
    blue = ColorCue(region=dict(x=100, y=100, width=120, height=80), hue=215, rise=0.001, pattern='area',
                    during_gauge=True, control='mouse_right', hold_ms=360, priority=10)
    heal = ColorCue(region=dict(x=10, y=200, width=100, height=12), hue=0, tolerance=180, below=0.35,
                    pattern='left_bar', during_gauge=True, control='r', hold_ms=220, priority=11)
    bloated_heal = ColorCue(region=dict(x=10, y=200, width=100, height=12), hue=0, tolerance=180, below=0.62,
                            retry_below=2, cooldown_ms=3500, pattern='left_bar', during_gauge=True, control='d', hold_ms=1100, priority=10)
    examples = [
        CueExample(width=640, height=360, cue=bloated_heal, source='a0', frames=[5]),
        CueExample(width=640, height=360, cue=heal, source='a1', frames=[10]),
        CueExample(width=640, height=360, cue=red, source='a1', frames=[20]),
        CueExample(width=640, height=360, cue=blue, source='a2', frames=[30]),
    ]
    standby = standby_cues_from_examples(examples, (640, 360), {'w', 'd', 'r', 'mouse_right'})
    # Rise attack-flash cues are prioritized first, bloated high-threshold retreat macro is excluded!
    assert len(standby) == 3
    assert standby[0].rise is not None and standby[1].rise is not None and standby[2].below == 0.35
    assert all(c.during_gauge is False for c in standby)

    import cv2
    png = cv2.imencode('.png', np.zeros((360, 640, 3), dtype=np.uint8))[1].tobytes()
    obs = NS(rect=(0, 0, 640, 360), image_width=640, image_height=360,
             reference_image=png, pixels=np.zeros((360, 640, 4), dtype=np.uint8))
    scope = NS(area=type(red.region)(x=0, y=0, width=640, height=360), anchor=None, threshold=0.8,
               tracker=None, combat_reflex=None, status_region=None, controls=('w', 'd', 'r', 'mouse_right'))
    detector = DriveDetector(obs, scope)
    short = ShortHorizon(frozenset(), {'w', 'd', 'r', 'mouse_right'}, lambda *a, **k: None)
    short.standby_guard = GuardPlan(control='mouse_right', hold_ms=360, earliest_ms=300, latest_ms=90, interrupt=True)
    short.standby_cues = standby

    from src.computer_use.realtime.drive import Drive
    writer, _edges, tick = scheduler_fixture()
    writer.short = short
    writer.detector = detector
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True)
    detector.publish(1, None)
    short.publish(1, None, guard=None, allow_experiment=False)
    tick(1.0, generation=1)
    # Dormant during exploration!
    assert writer.drive.cues == []
    assert detector.reference[1] is None

    # Confirmed damage wakes standby_guard + standby_cues at 0ms on the very next writer tick!
    short.wake_on_damage(1)
    assert short.guard is short.standby_guard
    tick(1.02, generation=1)
    assert len(writer.drive.cues) == 3
    assert detector.reference[1] is not None and detector.reference[1].cues is not None


def test_confirmed_damage_during_travel_publishes_single_urgent_review_refresh():
    from threading import Condition
    from src.computer_use.fast_actor.learning.recording import Episode, Sample
    from src.computer_use.realtime.drive import Drive
    from src.computer_use.realtime.visual_events import VisualEvents

    ep = Episode((128, 72), None, (), frozenset(), {'w', 'mouse_right'})
    ep.short.standby_guard = GuardPlan(control='mouse_right', hold_ms=360, earliest_ms=300, latest_ms=90, interrupt=True)
    ep.short.publish(2, None, guard=None, allow_experiment=False)

    visual = VisualEvents()
    review_before = visual.review
    writer = NS(
        generation=2,
        control_epoch=Event(),
        drive=Drive(view='pan', keys=['w'], travel=True),
        visual=visual,
        reactions=NS(meters=()),
        chunks=NS(cue_events=()),
        partner=None,
    )
    cond = Condition()
    engine = NS(condition=cond)
    match = NS(generation=2, resources=(), cue_diagnostics=())
    loss = Loss(frame=42, at_ms=1000, confirmed_ms=1020, before=1.0, after=0.7, decline_from=None)
    with cond:
        for seq in (42, 43):
            sig = NS(seq=seq, captured=1.0 + (seq - 42) * 0.02, match=match)
            ep._on_confirmed_loss(loss, sig, 2, writer, engine)

    assert ep.short.guard is ep.short.standby_guard
    assert review_before.is_set()
    assert visual.superseded_by == 'damage'
    assert visual.urgent is True
    assert len([e for e in visual.history if e['kind'] == 'damage']) == 1


def test_combat_drive_auto_carries_guard_while_travel_stays_dormant():
    from types import SimpleNamespace
    from src.computer_use.fast_actor.learning.attempt import Attempt
    from src.computer_use.fast_actor.live import Decision
    from src.computer_use.realtime.action_space import ActionChunk
    from src.computer_use.realtime.directions import STANDARD
    from src.computer_use.realtime.drive import Drive
    from src.computer_use.realtime.gauge import GaugeTrigger
    from src.computer_use.realtime.interception import Intercept
    from src.computer_use.realtime.move_playbook import CounterBeat, CounterProposal
    from src.computer_use.realtime.policy import Box

    standby = GuardPlan(control='mouse_right', hold_ms=360, earliest_ms=280, latest_ms=60, interrupt=True)
    short = ShortHorizon(frozenset(), {'w', 'a', 's', 'space', 'mouse_left', 'mouse_right'}, None)
    short.standby_guard = standby

    _, epoch, _, forecast, move = setup_guard()
    move.counter = CounterProposal(
        move_id=move.number,
        beats=[CounterBeat(control='mouse_right', at_ms=0, hold_ms=140)],
        earliest_ms=220, latest_ms=60, interrupt=True, reason='counter',
    ).to_move_counter(short.controls, authorized=True)

    attempt = Attempt.__new__(Attempt)
    attempt.published_cues = {}
    attempt.directions = STANDARD
    attempt.last_view_ms = 0
    attempt.selections = []
    attempt.pending_counters = {}
    attempt.controls = ('w', 'a', 's', 'space', 'mouse_left', 'mouse_right')
    attempt.strategy = SimpleNamespace(default_guard=None, detectors=SimpleNamespace(motor=SimpleNamespace(install_counter=lambda *a: None)))
    attempt.current = SimpleNamespace(
        frame=1, captured=0.0, receipt=SimpleNamespace(decision=1, source=None),
        player_assisted=False, player_actions=None, actor_actions=None, withheld=None,
    )
    attempt.effects = []
    attempt.course = None
    attempt.navigator = None
    attempt.episode = SimpleNamespace(short=short, clock=SimpleNamespace(moves={move.number: move}))

    # 1) Pure travel with guard omitted stays dormant AND disables MoveCounter experiments.
    travel = Decision(kind='drive', summary='run to boss', drive=Drive(view='pan', keys=['w'], travel=True))
    attempt.commit(travel, 1, None, measuring=False)
    assert short.guard is None and short.allow_experiment is False and short.combat_active is False

    # 1b) Non-combat wall-backup, pure camera pan, timed move+turn, bare forward move, and one-shot
    # observe_motion jump probe MUST NOT arm standby_guard or fire authorized MoveCounter!
    back_chunk = ActionChunk(preempt_movement=True, repeat=False, steps=[{'control': 's', 'at_ms': 0, 'duration_ms': 350}])
    jump_probe = ActionChunk(preempt_movement=False, repeat=False, steps=[{'control': 'space', 'at_ms': 0, 'duration_ms': 80}])
    non_combat_cases = [
        (11, Decision(kind='drive', summary='back off wall', drive=Drive(view='pan', keys=['s'], keys_ms=700, travel=False, chunk=back_chunk))),
        (12, Decision(kind='drive', summary='pan left at gate', drive=Drive(view='pan', keys=[], yaw=-420, pan_ms=600, travel=False))),
        (13, Decision(kind='drive', summary='detour around fence', drive=Drive(view='pan', keys=['w', 'a'], keys_ms=650, turn_deg=-45, travel=False))),
        (14, Decision(kind='drive', summary='close distance to boss', drive=Drive(view='pan', keys=['w'], travel=False))),
        (15, Decision(kind='drive', summary='test ledge vault', drive=Drive(view='pan', keys=['w'], keys_ms=500, observe_motion=True, travel=False, chunk=jump_probe))),
    ]
    for gen, dec in non_combat_cases:
        attempt.commit(dec, gen, None, measuring=False)
        assert short.guard is None and short.allow_experiment is False and short.combat_active is False
        short.offer_contact(forecast, move, gen, 2.0, epoch)
        assert short.opportunities[-1]['status'] == 'declined'
        assert short.appointment is None

    # 1c) Combat approach on stage entry with verifiable combat intent (no attack chunk yet, measuring=False)
    # MUST auto-arm standby_guard immediately! Test on_gauge, intercept, and on_loss approach intents.
    gauge = GaugeTrigger(
        region=Box(x=100, y=20, width=200, height=14),
        action=ActionChunk(preempt_movement=False, repeat=True, steps=[{'control': 'mouse_left', 'at_ms': 0, 'duration_ms': 90}]),
    )
    intercept = Intercept(
        x=0.5, y=0.6, radius=0.2,
        response=ActionChunk(preempt_movement=True, repeat=False, steps=[{'control': 'mouse_right', 'at_ms': 0, 'duration_ms': 140}]),
    )
    loss_resp = ActionChunk(preempt_movement=True, repeat=False, steps=[{'control': 'mouse_right', 'at_ms': 0, 'duration_ms': 160}])
    for gen, dec in (
        (16, Decision(kind='drive', summary='approach boss', drive=Drive(view='pan', keys=['w'], travel=False, on_gauge=gauge))),
        (17, Decision(kind='drive', summary='approach enemy', intercept=intercept, drive=Drive(view='pan', keys=['w'], travel=False))),
        (18, Decision(kind='drive', summary='cautious approach', on_loss=loss_resp, drive=Drive(view='pan', keys=['w'], travel=False))),
    ):
        attempt.commit(Decision(kind='drive', summary='reset travel', drive=Drive(view='pan', keys=['w'], travel=True)), gen * 10, None, measuring=False)
        assert short.guard is None and short.combat_active is False
        attempt.commit(dec, gen, None, measuring=False)
        assert short.guard == standby and short.allow_refine is True and short.combat_active is True

    # 2) Combat drive (travel=False + action chunk) with guard omitted keeps standby_guard + refinement!
    atk = ActionChunk(preempt_movement=False, repeat=True, steps=[{'control': 'mouse_left', 'at_ms': 0, 'duration_ms': 90}])
    combat = Decision(kind='drive', summary='combo', drive=Drive(view='pan', keys=['w'], travel=False, chunk=atk))
    attempt.commit(combat, 2, None, measuring=False)
    assert short.guard == standby and short.allow_refine is True

    # 3) Follow-up heal/reposition combat drive (travel=False, no chunk, no guard) keeps active guard!
    reposition = Decision(kind='drive', summary='step back', drive=Drive(view='pan', keys=['w'], travel=False))
    attempt.commit(reposition, 3, None, measuring=False)
    assert short.guard == standby and short.combat_active is True

    # 4) Explicit defer_guard=True disarms guard and MoveCounter cleanly.
    disarm = Decision(kind='drive', summary='defer', defer_guard=True, drive=Drive(view='pan', keys=['w'], travel=False))
    attempt.commit(disarm, 4, None, measuring=False)
    assert short.guard is None and short.allow_experiment is False and short.combat_active is False
    short.offer_contact(forecast, move, 4, 2.0, epoch)
    assert short.opportunities[-1]['status'] == 'declined'

    # 5) Confirmed damage wakes standby_guard and carries through legitimate combat continuation,
    # then switching back to pure traversal disarms cleanly.
    short.wake_on_damage(4)
    assert short.guard == standby and short.combat_active is True
    attempt.commit(reposition, 5, None, measuring=False)
    assert short.guard == standby and short.combat_active is True
    attempt.commit(travel, 6, None, measuring=False)
    assert short.guard is None and short.allow_experiment is False and short.combat_active is False


def test_tactical_defer_disarms_carried_standby_and_reports_retained_explicit_guard():
    from src.computer_use.realtime.move_playbook import CounterBeat, CounterProposal

    class DeferModel:
        def structured_review(self, name, model, instructions, description, *, images, prompt_text, cancel, constrain):
            return Choice(interaction=None, experiment=None, used_note=False, reason='No visible enemy or combat threat.')

        def close(self):
            pass

    actor, episode, sample, epoch = session(DeferModel(), NS(fast_note=None))
    short = episode.short
    standby = GuardPlan(control='f', earliest_ms=220, latest_ms=60, hold_ms=180, interrupt=True)
    short.standby_guard = standby
    move = setup_guard()[4]
    episode.clock.moves[move.number] = move
    move.counter = CounterProposal(
        move_id=move.number,
        beats=[CounterBeat(control='f', at_ms=0, hold_ms=140)],
        earliest_ms=220, latest_ms=60, interrupt=True, reason='per-move counter',
    ).to_move_counter(short.controls, authorized=True)
    forecast = Forecast(move.number, 20, 600, 900, 0.8, 1.0, False)

    # Policy 6 carries standby guard (guard_explicit=False); TacticalActor sees no enemy on policy 6.
    short.publish(6, None, guard=standby, allow_experiment=True, carried_standby=True, combat_active=True)
    actor.tick(episode, replace(sample, policy=6, frame=904), epoch, Event())
    actor.workers[-1].join(2)
    actor.tick(episode, replace(sample, policy=6, frame=905), epoch, Event())

    # Policy 7 also carries standby guard (no explicit Main Actor decision.guard on policy 7).
    short.publish(7, None, guard=standby, allow_experiment=True, allow_prompt=True, carried_standby=True, combat_active=True)
    actor.apply(short, epoch, 7, 978)
    assert short.guard is None and short.combat_active is False
    ev = actor.events[-1]
    assert ev['status'] == 'deferred' and ev['guard_applied'] is True and ev['guard_active'] is False
    assert ev['applied_policy'] == 7 and ev['applied_frame'] == 978
    # Neither standby_guard nor authorized per-move MoveCounter may fire after deferred verdict!
    short.offer_contact(forecast, move, 7, 2.0, epoch)
    assert short.opportunities[-1]['status'] == 'declined' and short.appointment is None

    # Now contrast: Policy 8 explicitly authors a new Main Actor guard -> stale proposal from Policy 7
    # MUST NOT disarm it, and MUST report status='guard_retained' (never falsely claiming 'deferred')!
    explicit_plan = GuardPlan(control='w', earliest_ms=240, latest_ms=60, hold_ms=160, interrupt=True)
    now = monotonic()
    actor.advisor = NS(fast_note=NS(source=9, text='recheck', ready=now, started=now, cancel=Event()))
    actor.tick(episode, replace(sample, policy=7, frame=1002), epoch, Event())
    actor.workers[-1].join(2)
    actor.tick(episode, replace(sample, policy=7, frame=1003), epoch, Event())
    short.publish(8, None, guard=explicit_plan, allow_experiment=True, allow_prompt=True, carried_standby=False, combat_active=True)
    actor.apply(short, epoch, 8, 1020)
    assert short.guard is explicit_plan and short.combat_active is True
    ev2 = actor.events[-1]
    assert ev2['status'] == 'guard_retained' and ev2['guard_applied'] is False and ev2['guard_active'] is True
    assert ev2['applied_policy'] == 8 and ev2['applied_frame'] == 1020

    # Unarmed combat_active=True (allow_experiment=True) followed by TacticalActor plan=None also blocks MoveCounter!
    short.publish(9, None, guard=None, allow_experiment=True, combat_active=True)
    now2 = monotonic()
    actor.advisor = NS(fast_note=NS(source=10, text='clear', ready=now2, started=now2, cancel=Event()))
    actor.tick(episode, replace(sample, policy=9, frame=1100), epoch, Event())
    actor.workers[-1].join(2)
    actor.tick(episode, replace(sample, policy=9, frame=1101), epoch, Event())
    actor.apply(short, epoch, 9, 1105)
    assert short.guard is None and short.combat_active is False
    short.offer_contact(forecast, move, 9, 2.0, epoch)
    assert short.opportunities[-1]['status'] == 'declined' and short.appointment is None
    actor.close()


def test_measuring_retire_and_defer_preserve_combat_boundaries_without_counter_misfire():
    from types import SimpleNamespace
    from src.computer_use.fast_actor.learning.attempt import Attempt
    from src.computer_use.fast_actor.live import Decision
    from src.computer_use.realtime.directions import STANDARD
    from src.computer_use.realtime.drive import Drive
    from src.computer_use.realtime.move_playbook import CounterBeat, CounterProposal

    standby = GuardPlan(control='mouse_right', hold_ms=340, earliest_ms=260, latest_ms=40, interrupt=True)
    short = ShortHorizon(frozenset(), {'w', 'mouse_right'}, None)
    short.standby_guard = standby
    _, epoch, _, forecast, move = setup_guard()
    move.counter = CounterProposal(
        move_id=move.number,
        beats=[CounterBeat(control='mouse_right', at_ms=0, hold_ms=140)],
        earliest_ms=220, latest_ms=60, interrupt=True, reason='counter',
    ).to_move_counter(short.controls, authorized=True)

    attempt = Attempt.__new__(Attempt)
    attempt.published_cues = {}
    attempt.directions = STANDARD
    attempt.last_view_ms = 0
    attempt.selections = []
    attempt.pending_counters = {}
    attempt.controls = ('w', 'mouse_right')
    attempt.strategy = SimpleNamespace(default_guard=None, detectors=SimpleNamespace(motor=SimpleNamespace(install_counter=lambda *a: None)))
    attempt.current = SimpleNamespace(
        frame=1, captured=0.0, receipt=SimpleNamespace(decision=1, source=None),
        player_assisted=False, player_actions=None, actor_actions=None, withheld=None,
    )
    attempt.effects = []
    attempt.course = None
    attempt.navigator = None
    attempt.episode = SimpleNamespace(short=short, clock=SimpleNamespace(moves={move.number: move}))

    # 1) Measuring=True on travel arms standby_guard immediately.
    travel = Decision(kind='drive', summary='advance under boss bar', drive=Drive(view='pan', keys=['w'], travel=True))
    attempt.commit(travel, 1, None, measuring=True)
    assert short.guard == standby and short.measured_guard is True and short.combat_active is True

    # 2) Explicit defer_guard=True disarms even during measuring=True.
    defer_in_fight = Decision(kind='drive', summary='defer now', defer_guard=True, drive=Drive(view='pan', keys=['w'], travel=False))
    attempt.commit(defer_in_fight, 2, None, measuring=True)
    assert short.guard is None and short.allow_experiment is False and short.combat_active is False
    short.offer_contact(forecast, move, 2, 2.0, epoch)
    assert short.opportunities[-1]['status'] == 'declined'

    # 3) Re-arm via measuring=True, then retire_measured_choices (encounter bar vanished):
    #    MoveCounter must NOT misfire and next non-combat camera pan must NOT resurrect standby_guard!
    attempt.commit(travel, 3, None, measuring=True)
    assert short.guard == standby and short.combat_active is True
    short.retire_measured_choices(3)
    assert short.guard is None and short.allow_experiment is True and short.combat_active is False
    short.offer_contact(forecast, move, 3, 2.0, epoch)
    assert short.opportunities[-1]['status'] == 'declined' and short.appointment is None
    pan = Decision(kind='drive', summary='look around after fight', drive=Drive(view='pan', keys=[], yaw=-300, pan_ms=500, travel=False))
    attempt.commit(pan, 4, None, measuring=False)
    assert short.guard is None and short.allow_experiment is False and short.combat_active is False


def test_plan_accepts_full_length_debrief_evidence():
    from src.computer_use.fast_actor.learning.contracts import Stage
    from src.computer_use.fast_actor.learning.planning import Plan

    long_ev = '证' * 320
    plan = Plan(
        anchor=long_ev[:150],
        confidence='partial',
        rejected_path='',
        next_stage=Stage(objective='obj', tactic='tac', verify='ver', abandon_if='ab'),
        later=[],
        decisive_evidence=long_ev,
    )
    assert len(plan.decisive_evidence) == 320


def test_pending_stillness_wake_is_cancelled_when_damage_arms_guard():
    from src.computer_use.realtime.drive import Drive

    writer, _edges, tick = scheduler_fixture()
    short = ShortHorizon(frozenset(), {'w', 'mouse_right'}, lambda *a, **k: None)
    short.standby_guard = GuardPlan(control='mouse_right', hold_ms=340, earliest_ms=260, latest_ms=20, interrupt=True)
    writer.short = short
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True)
    short.publish(1, None, guard=None, allow_experiment=False)
    tick(1.0, generation=1)
    # Simulate a travel stillness timer already scheduled right before combat damage wakes standby_guard.
    writer._stillness_wake_at = 1.05
    writer._stillness_resume_pending = True
    short.wake_on_damage(1)
    tick(1.10, generation=1)
    assert writer._stillness_wake_at is None
    assert not any(ev['kind'] == 'stillness' for ev in writer.visual.history)


def test_structured_review_grounding_retry_preserves_displayed_frames_and_adds_empty_fallback():
    import json
    from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
    from src.computer_use.realtime.policy import Contract

    class Dummy(Contract):
        evidence_frame: int

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)
    prompts: list[str] = []

    def fake_request(*, instructions, tool, prompt_text, images, cancel):
        prompts.append(prompt_text)
        return json.dumps({'evidence_frame': 9999 if len(prompts) < 3 else 8518})

    client._request_function = fake_request
    long_ids = list(range(8000, 8600, 20))

    def validate(res):
        if res.evidence_frame != 8518:
            raise ValueError(
                f'Review cites frames not supplied. Invalid=[{res.evidence_frame}]: '
                f'encounters[1].last=8554 (nearest valid=8518). ONLY use displayed_frame_ids={long_ids}'
            )

    out = client.structured_review('dummy', Dummy, 'inst', 'desc', prompt_text='base', images=[], cancel=Event(), validate=validate)
    assert out.evidence_frame == 8518
    assert len(prompts) == 3
    assert '8580' in prompts[1]  # NOT truncated at 420 chars!
    assert '8580' in prompts[2]
    # Dummy has no encounters/designs/strikes; retry must NOT inject non-existent keys or tell the model to wipe lists.
    assert 'set "encounters": []' not in prompts[2]
    assert 'keeping all other valid fields' in prompts[2]


def test_attempt_bind_caps_active_prior_impacts_to_prevent_perception_lag():
    from types import SimpleNamespace
    from src.computer_use.fast_actor.learning.attempt import Attempt

    fake_impacts = tuple(
        SimpleNamespace(timing=SimpleNamespace(evidence=SimpleNamespace(key=f'k{i:03d}')))
        for i in range(120)
    )
    attempt = Attempt.__new__(Attempt)
    attempt.options = SimpleNamespace(resource=None, teachings=())
    attempt.instructions = ''
    attempt.tutor = None
    attempt.tactics = None
    attempt.archive = SimpleNamespace(record_impacts=lambda *a: True, impacts=fake_impacts)
    ep = SimpleNamespace(
        size=(1280, 720),
        short=SimpleNamespace(standby_guard=None, standby_cues=()),
        damage=SimpleNamespace(persist=None),
        prior_impacts=(),
        clock=SimpleNamespace(refuted_impacts=frozenset()),
        tutor=None,
        tactics=None,
        monitor=SimpleNamespace(install=lambda *a: None),
        resource=None,
    )
    attempt.strategy = SimpleNamespace(
        begin=lambda *a: ep,
        default_guard=None,
        detectors=SimpleNamespace(motor=SimpleNamespace(refuted_impacts={'k119', 'k118'})),
        curriculum=SimpleNamespace(rules=()),
        cue_examples=[],
    )
    scope = SimpleNamespace(area=SimpleNamespace(width=1280, height=720), controls=('w', 'mouse_right'))
    attempt.bind(scope)
    assert len(ep.prior_impacts) == 48
    keys = [s.timing.evidence.key for s in ep.prior_impacts]
    assert 'k119' not in keys and 'k118' not in keys
    assert keys[-1] == 'k117' and keys[0] == 'k070'


def test_episode_keeps_eligible_rules_live_and_covers_all_unvalidated_shadow_rules():
    from src.computer_use.fast_actor.learning.recording import Episode
    from src.computer_use.realtime.anticipation import Rule
    from src.computer_use.realtime.visual_pattern import Design, Pattern
    from tests.test_computer_use_temporal_objects import BAR, SIZE, scene

    def _rule(num: int) -> Rule:
        design = Design(
            subject=f'r{num}', method='resource_loss', example=1, contact=5,
            object_box=None, search=None, hue=None, prediction='loss',
        )
        return Rule(num, Pattern(design), 'drop', 0.05, 500, 100, 800)

    rules = tuple(_rule(i) for i in range(1, 25))
    eligible = frozenset({2, 5})
    ep = Episode(SIZE, BAR, rules, eligible, ['w'])
    try:
        assert set(ep.predictors) == {2, 5}
        assert ep.short.eligible == eligible
        assert set(ep.shadow.rule_ids) == set(range(1, 25)) - {2, 5}
        for i in range(4):
            st = ep.sample(i, i * 65, scene(i), 1)
            assert set(st.objects) == {2, 5}
        clip = ep.clip()
        assert all(set(s.detectors) == set(range(1, 25)) for s in clip.samples)
    finally:
        ep.shadow.close(wait=True)


def test_candidate_retires_stale_unvalidated_rule_after_negative_clips():
    from src.computer_use.fast_actor.learning.field_trials import (
        Candidate, STALE_UNVALIDATED_CLIPS, STALE_UNVALIDATED_MS,
    )
    from src.computer_use.fast_actor.learning.recording_types import Clip
    from src.computer_use.fast_actor.learning.replay import Score
    from src.computer_use.realtime.anticipation import Rule
    from src.computer_use.realtime.visual_pattern import Design, Pattern

    design = Design(
        subject='old_boss', method='resource_loss', example=1, contact=5,
        object_box=None, search=None, hue=None, prediction='loss',
    )
    rule = Rule(1, Pattern(design), 'drop', 0.05, 500, 100, 800)
    cand = Candidate(
        rule=rule,
        training=Score(leads_ms=(200,), matched=(5,), unmatched=(), unknown=(), late=(), eligible_losses=1, observed_negative_ms=1000),
        origin='orig',
        tested={f'c{i}' for i in range(STALE_UNVALIDATED_CLIPS - 1)},
        validated=0,
        negative_ms=STALE_UNVALIDATED_MS,
    )
    empty_clip = Clip((), (), (), ())
    res = cand.check(empty_clip, 'final_clip')
    assert cand.failed == 'unvalidated_stale'
    assert res['suspended'] == 'unvalidated_stale'










