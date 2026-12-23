"""Regression tests for motor_learning.outcome classification and validation contracts."""
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.motor_learning import outcome
from src.computer_use.fast_actor.learning.recording import Clip, Edge
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.resource_signal import Loss
from tests.test_computer_use_move_clock import NOTE, film, setup_guard


def _make_trial_clip(f, move, *, event_overrides=None, edges=None, losses=(), player_actions=None):
    event = dict(
        frame=f.frame,
        policy=1,
        reason='timed_guard',
        move=move.number,
        control='f',
        companion=None,
        hold_ms=140,
        lead_ms=120,
        state='finished',
        presses={'f': 1},
    )
    if event_overrides:
        event.update(event_overrides)
    if edges is None:
        edges = (Edge(720, 1, 'f', True, 0, 0, f.frame),)
    base = film(4)
    samples = list(base.samples)
    for idx, loss in losses:
        samples[idx] = replace(samples[idx], loss=loss)
    return replace(
        base,
        samples=tuple(samples),
        forecasts=(f,),
        trials=(event,),
        inputs=edges,
        player_actions=player_actions,
    )


@pytest.mark.parametrize(
    'bar_deltas,hp_delta',
    [
        ({1: 0.0, 2: 0.0}, 0.0),
        ({2: 0.0, 3: 0.0064}, 0.0),
        ({1: 0.0}, None),
        ({1: -0.15}, 0.0),
        (None, None),
    ],
)
def test_guard_never_upgrades_to_perfect_from_bar_or_hp_deltas(bar_deltas, hp_delta):
    _, _, _, f, move = setup_guard()
    clip = _make_trial_clip(
        f,
        move,
        event_overrides=dict(bar_deltas=bar_deltas, hp_delta=hp_delta),
    )
    note = NOTE.model_copy(update=dict(move=move.number, outcome='guard'))
    res = outcome(clip, f, note, 840, NS(ms=600), move)
    assert res == 'guard'
    assert len(move.trials) == 1
    assert move.trials[0].result == 'guard'
    assert move.trials[0].actual_ms == 120


def test_impact_key_guard_vs_perfect_produces_distinct_next_lead():
    impact_key = 'a' * 32
    sample_ms = 10000
    press_ms = sample_ms + 111
    contact_ms = press_ms + 173
    f_imp = Forecast(None, 15, sample_ms, sample_ms + 269, 0.85, 1.0, False, source='impact', subject=1, impact_key=impact_key)

    def record(visual_outcome: str):
        _, _, _, _, move = setup_guard()
        event = dict(
            frame=f_imp.frame,
            policy=19,
            reason='timed_guard',
            move=None,
            impact_key=impact_key,
            control='mouse_right',
            companion=None,
            hold_ms=510,
            lead_ms=160,
            state='finished',
            presses={'mouse_right': 1},
            bar_deltas={'2': 0.0, '3': 0.0064},
            hp_delta=0.0,
        )
        clip = Clip((), (Edge(press_ms, 19, 'mouse_right', True, 0, 0, f_imp.frame),), (f_imp,), (event,))
        res = outcome(clip, f_imp, NS(outcome=visual_outcome), contact_ms, NS(ms=sample_ms), move)
        assert res == visual_outcome
        assert len(move.trials) == 1
        assert move.trials[0].result == visual_outcome
        assert move.trials[0].actual_ms == 173
        return move

    move_guard = record('guard')
    move_perfect = record('perfect')

    plan = GuardPlan(control='mouse_right', hold_ms=510, earliest_ms=260, latest_ms=20)
    guard_181 = move_guard.experiment(plan, available_ms=181)
    perfect_181 = move_perfect.experiment(plan, available_ms=181)
    assert guard_181 == 138
    assert perfect_181 == 181
    assert guard_181 < perfect_181

    guard_260 = move_guard.experiment(plan, available_ms=260)
    perfect_260 = move_perfect.experiment(plan, available_ms=260)
    assert guard_260 == 138
    assert perfect_260 == 170
    assert guard_260 < perfect_260


@pytest.mark.parametrize('visual_outcome', ['perfect', 'guard', 'hit', 'evade'])
def test_outcome_preserves_explicit_visual_classification(visual_outcome):
    _, _, _, f, move = setup_guard()
    clip = _make_trial_clip(
        f,
        move,
        event_overrides=dict(bar_deltas={2: 0.0, 3: 0.0064}, hp_delta=0.0),
    )
    note = NOTE.model_copy(update=dict(move=move.number, outcome=visual_outcome))
    res = outcome(clip, f, note, 840, NS(ms=600), move)
    assert res == visual_outcome
    assert len(move.trials) == 1
    assert move.trials[0].result == visual_outcome


@pytest.mark.parametrize('visual_outcome', ['miss', 'unknown'])
def test_outcome_rejects_non_guard_test_labels(visual_outcome):
    _, _, _, f, move = setup_guard()
    clip = _make_trial_clip(f, move)
    note = NOTE.model_copy(update=dict(move=move.number, outcome=visual_outcome))
    assert outcome(clip, f, note, 840, NS(ms=600), move) == 'not_a_guard_test'
    assert not move.trials


@pytest.mark.parametrize('visual_outcome', ['guard', 'perfect', 'evade'])
def test_outcome_rejects_conflicting_loss_for_non_hit_and_accepts_hit(visual_outcome):
    _, _, _, f, move = setup_guard()
    loss = Loss(frame=21, at_ms=840, confirmed_ms=860, before=1.0, after=0.8)
    clip = _make_trial_clip(f, move, losses=((21, loss),))
    note = NOTE.model_copy(update=dict(move=move.number, outcome=visual_outcome))
    assert outcome(clip, f, note, 840, NS(ms=600), move) == 'conflicting_feedback'
    assert not move.trials

    hit_note = NOTE.model_copy(update=dict(move=move.number, outcome='hit'))
    assert outcome(clip, f, hit_note, 840, NS(ms=600), move) == 'hit'
    assert move.trials[-1].result == 'hit'


def test_outcome_preserves_handoff_late_confound_assisted_and_missing_edge_checks():
    # 1) Preempted base key release at exactly +40ms is accepted; +41ms is late_or_confounded.
    _, _, _, f, move_ok = setup_guard()
    edges_40 = (
        Edge(500, 1, 'w', True, 0, 0),
        Edge(720, 1, 'f', True, 0, 0, f.frame),
        Edge(760, 1, 'w', False, 0, 0),
    )
    clip_40 = _make_trial_clip(f, move_ok, edges=edges_40)
    assert outcome(clip_40, f, NOTE.model_copy(update=dict(move=move_ok.number, outcome='guard')), 840, NS(ms=600), move_ok) == 'guard'

    _, _, _, f, move_late_rel = setup_guard()
    edges_41 = (
        Edge(500, 1, 'w', True, 0, 0),
        Edge(720, 1, 'f', True, 0, 0, f.frame),
        Edge(761, 1, 'w', False, 0, 0),
    )
    clip_41 = _make_trial_clip(f, move_late_rel, edges=edges_41)
    assert outcome(clip_41, f, NOTE.model_copy(update=dict(move=move_late_rel.number, outcome='guard')), 840, NS(ms=600), move_late_rel) == 'late_or_confounded'
    assert not move_late_rel.trials

    # 2) Press strictly after contact is late_or_confounded.
    _, _, _, f, move_late = setup_guard()
    clip_late = _make_trial_clip(f, move_late, edges=(Edge(845, 1, 'f', True, 0, 0, f.frame),))
    assert outcome(clip_late, f, NOTE.model_copy(update=dict(move=move_late.number, outcome='guard')), 840, NS(ms=600), move_late) == 'late_or_confounded'
    assert not move_late.trials

    # 3) Missing or transferred press edge is shared_or_incomplete.
    _, _, _, f, move_missing = setup_guard()
    clip_missing = _make_trial_clip(f, move_missing, edges=())
    assert outcome(clip_missing, f, NOTE.model_copy(update=dict(move=move_missing.number, outcome='guard')), 840, NS(ms=600), move_missing) == 'shared_or_incomplete'
    clip_xfer = _make_trial_clip(f, move_missing, edges=(Edge(720, 1, 'f', True, 0, 0, f.frame, True),))
    assert outcome(clip_xfer, f, NOTE.model_copy(update=dict(move=move_missing.number, outcome='guard')), 840, NS(ms=600), move_missing) == 'shared_or_incomplete'
    assert not move_missing.trials

    # 4) Player assistance during window is shared_or_incomplete.
    _, _, _, f, move_assist = setup_guard()
    player = dict(incomplete=False, through_ms=1120, actions=[dict(at_ms=700, duration_ms=150)])
    clip_assist = _make_trial_clip(f, move_assist, player_actions=player)
    assert outcome(clip_assist, f, NOTE.model_copy(update=dict(move=move_assist.number, outcome='guard')), 840, NS(ms=600), move_assist) == 'shared_or_incomplete'
    assert not move_assist.trials

    # 5) Incomplete chord (missing companion or companion released before main press).
    _, _, _, f, move_chord = setup_guard()
    clip_no_comp = _make_trial_clip(
        f,
        move_chord,
        event_overrides=dict(companion='d', presses={'f': 1, 'd': 1}),
        edges=(Edge(720, 1, 'f', True, 0, 0, f.frame),),
    )
    assert outcome(clip_no_comp, f, NOTE.model_copy(update=dict(move=move_chord.number, outcome='evade')), 840, NS(ms=600), move_chord) == 'incomplete_chord'

    clip_broken_chord = _make_trial_clip(
        f,
        move_chord,
        event_overrides=dict(companion='d', presses={'f': 1, 'd': 1}),
        edges=(
            Edge(710, 1, 'd', True, 0, 0, f.frame),
            Edge(715, 1, 'd', False, 0, 0, f.frame),
            Edge(720, 1, 'f', True, 0, 0, f.frame),
        ),
    )
    assert outcome(clip_broken_chord, f, NOTE.model_copy(update=dict(move=move_chord.number, outcome='evade')), 840, NS(ms=600), move_chord) == 'incomplete_chord'
    assert not move_chord.trials
