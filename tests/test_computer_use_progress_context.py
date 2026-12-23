"""Tests for compact consecutive non-progress facts in ProgressLedger.context()."""
from __future__ import annotations

import json

import numpy as np
import pytest

from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger
from src.computer_use.fast_actor.route_memory import RouteView
from src.computer_use.realtime.drive_feedback import DriveFeedback


def _review(effect: str = 'unchanged', *, place: str = 'stone terrace', revisit: int | None = None,
            milestone: str = '', evidence: str = 'landmarks unchanged',
            goal_progress: str | None = None, affected_subject: str | None = None):
    if goal_progress is None:
        if effect in ('crossed', 'objective_changed', 'verified_action'):
            goal_progress = 'advances_goal' if milestone else 'neutral'
        elif effect == 'uncertain':
            goal_progress = 'unclear'
        else:
            goal_progress = 'neutral'
    if affected_subject is None:
        if effect == 'crossed':
            affected_subject = 'route_or_stage'
        elif effect in ('objective_changed', 'verified_action'):
            affected_subject = 'goal_target'
        elif effect == 'uncertain':
            affected_subject = 'unclear'
        else:
            affected_subject = 'unrelated_or_view'
    return EffectReview(place=place, revisit=revisit, effect=effect,
                        goal_progress=goal_progress, affected_subject=affected_subject,
                        limitation='', evidence=evidence, milestone=milestone, note='')


def _route(*, relative_counts: tuple[int, int] = (0, 0), discontinuity: bool = False,
           counts_per_revolution: int | None = None) -> RouteView:
    return RouteView(
        signature=np.zeros((8, 12, 20), dtype=np.float32), geometry=None, movement_ms=(),
        relative_counts=relative_counts, counts_per_revolution=counts_per_revolution, discontinuity=discontinuity,
    )


def _obs(ledger: ProgressLedger, index: int, controls=(), *, scope=(1,), live: bool = True,
         measuring: bool = False, route: RouteView | None = None,
         player_assisted: bool = False, player_actions: dict | None = None, data: str | None = None):
    return ledger.observe(
        scope,
        index,
        ('view', 'image/jpeg', data or f'frame-{index}'),
        controls,
        live,
        measuring=measuring,
        route=route,
        player_assisted=player_assisted,
        player_actions=player_actions,
    )


def test_node_id_drift_preserves_consecutive_non_progress_without_merging_nodes():
    priors = tuple(f'prior_{i}' for i in range(1, 50))
    ledger = ProgressLedger(None, prior_landmarks=priors)
    _obs(ledger, 42)
    # Obs 43 establishes a session-node-42 -> prior -42 unchanged step.
    ledger.record(_obs(ledger, 43, ('w',)), _review('unchanged', revisit=-42))
    # Repeated attempts at prior -42, then revisit drifts -42 -> 42 -> -42 -> -7.
    sequence = [
        (44, ('d', 'w'), 'view_only', -42, 'terrace lower'),
        (45, ('d', 'w'), 'unchanged', -42, 'terrace'),
        (46, ('d',), 'unchanged', -42, 'terrace'),
        (47, ('d',), 'unchanged', -42, 'terrace'),
        (48, ('d', 's'), 'unchanged', -42, 'terrace edge'),
        (49, ('d',), 'unchanged', -42, 'terrace'),
        (50, ('d',), 'unchanged', -42, 'terrace'),
        (51, ('d',), 'unchanged', -42, 'terrace'),
        (52, ('w',), 'unchanged', -42, 'terrace'),
        (53, ('w',), 'unchanged', -42, 'terrace'),
        (54, ('d',), 'unchanged', -42, 'terrace'),
        (55, ('d',), 'unchanged', -42, 'terrace'),
        (56, ('d', 'w'), 'unchanged', 42, 'terrace'),
        (57, ('d', 'w'), 'unchanged', 42, 'terrace'),
        (58, ('d', 'w'), 'unchanged', -42, 'terrace'),
        (59, ('d', 's'), 'unchanged', -42, 'terrace'),
        (60, ('d', 's', 'w'), 'unchanged', -42, 'terrace'),
        (61, ('d', 'w'), 'unchanged', -42, 'terrace'),
        (62, ('d', 'move_relative', 'w'), 'view_only', -7, 'terrace'),
    ]
    snapshots = {}
    for idx, keys, eff, rev, place in sequence:
        ledger.record(_obs(ledger, idx, keys), _review(eff, place=place, revisit=rev))
        snapshots[idx] = ledger.context()

    # Nodes are NOT merged by abs(node_id): 56/57 remain positive 42, 58 returns to -42, 62 is -7.
    assert snapshots[55]['last_reviewed_node'] == -42
    assert snapshots[56]['last_reviewed_node'] == 42
    assert snapshots[58]['last_reviewed_node'] == -42
    assert snapshots[62]['last_reviewed_node'] == -7
    # Legacy node-scoped unverified_exits keeps existing protocol (drops on drift and empties at 62).
    assert [u['at'] for u in snapshots[55]['unverified_exits']] == [52, 53, 54, 55]
    assert [u['at'] for u in snapshots[56]['unverified_exits']] == [43]
    assert snapshots[62]['unverified_exits'] == []

    # Recent consecutive non-progress retains full active-control interval facts across every drift.
    rnp56 = snapshots[56]['recent_non_progress']
    assert rnp56['intervals'] == 14
    assert rnp56['obs_range'] == [43, 56]
    assert rnp56['control_active_intervals'] == 14
    assert rnp56['observe_only_intervals'] == 0
    assert rnp56['controls_basis'] == 'active_in_interval_including_holds'
    assert 'pressed' not in rnp56 and 'attempts' not in rnp56
    assert rnp56['effects'] == {'unchanged': 13, 'view_only': 1}
    assert 'obstructed' not in rnp56['effects']
    by_key56 = {(tuple(a['controls']), a['effect']): a for a in rnp56['by_controls']}
    assert by_key56[(('d',), 'unchanged')]['intervals'] == 7
    assert by_key56[(('d', 'w'), 'unchanged')]['intervals'] == 2
    assert by_key56[(('d', 'w'), 'unchanged')]['at'] == [45, 56]

    rnp62 = snapshots[62]['recent_non_progress']
    assert rnp62['intervals'] == 20
    assert rnp62['obs_range'] == [43, 62]
    assert rnp62['control_active_intervals'] == 20
    assert rnp62['effects'] == {'unchanged': 18, 'view_only': 2}
    assert rnp62['view_changes'] == {
        'view_only': 2,
        'camera_turns': 1,
        'last_view_only_at': 62,
        'last_camera_turn_at': 62,
    }
    by_key62 = {(tuple(a['controls']), a['effect']): a for a in rnp62['by_controls']}
    assert by_key62[(('d', 'move_relative', 'w'), 'view_only')]['at'] == [62]
    assert by_key62[(('d', 'w'), 'unchanged')]['intervals'] == 5
    assert by_key62[(('d',), 'unchanged')]['intervals'] == 7
    assert len(by_key62[(('d',), 'unchanged')]['at']) == 4
    # Unverified effects are never relabeled as obstructed.
    assert all(a['effect'] != 'obstructed' for a in rnp62['by_controls'])


def test_distinguishes_observe_only_camera_only_and_active_control_intervals_including_holds():
    ledger = ProgressLedger(None)
    feedback = DriveFeedback(lambda: 1.0)
    _obs(ledger, 1, route=_route())
    # Pure observation (no input) and camera-only intervals.
    ledger.record(_obs(ledger, 2, feedback.take(set())['dispatched'], route=_route()), _review('unchanged'))
    ledger.record(
        _obs(ledger, 3, ('move_relative',), route=_route(relative_counts=(240, -15))),
        _review('view_only'),
    )
    # Single continuous hold of 'd'+'w' across obs 4 (press), obs 5 (carried hold, no new press),
    # and obs 6 (release only): retains active-control evidence without mislabeling as independent presses.
    feedback.record('w', True, 0, 0)
    feedback.record('d', True, 0, 0)
    ledger.record(_obs(ledger, 4, feedback.take({'w', 'd'})['dispatched'], route=_route()), _review('unchanged'))
    ledger.record(_obs(ledger, 5, feedback.take({'w', 'd'})['dispatched'], route=_route()), _review('unchanged'))
    feedback.record('w', False, 0, 0)
    feedback.record('d', False, 0, 0)
    ledger.record(
        _obs(ledger, 6, feedback.take(set())['dispatched'], route=_route()),
        _review('obstructed', evidence='blocked by stone railing'),
    )
    ledger.record(
        _obs(ledger, 7, ('move_relative',), route=_route(relative_counts=(-240, 15))),
        _review('unchanged'),
    )

    rnp = ledger.context()['recent_non_progress']
    assert rnp['intervals'] == 6
    assert rnp['obs_range'] == [2, 7]
    assert rnp['control_active_intervals'] == 3
    assert rnp['camera_only_intervals'] == 2
    assert rnp['observe_only_intervals'] == 1
    assert rnp['controls_basis'] == 'active_in_interval_including_holds'
    assert 'pressed' not in rnp and 'attempts' not in rnp
    assert rnp['effects'] == {'unchanged': 4, 'view_only': 1, 'obstructed': 1}
    assert rnp['view_changes'] == {
        'view_only': 1,
        'camera_turns': 2,
        'last_view_only_at': 3,
        'last_camera_turn_at': 7,
        'mouse_dxy': [0, 0],
    }
    by_key = {(a['kind'], tuple(a['controls']), a['effect']): a for a in rnp['by_controls']}
    assert by_key[('observe_only', (), 'unchanged')] == dict(
        controls=[], kind='observe_only', effect='unchanged', intervals=1, at=[2],
    )
    assert by_key[('camera_only', ('move_relative',), 'view_only')]['at'] == [3]
    assert by_key[('camera_only', ('move_relative',), 'unchanged')]['at'] == [7]
    assert by_key[('control_active', ('d', 'w'), 'unchanged')] == dict(
        controls=['d', 'w'], kind='control_active', effect='unchanged', intervals=2, at=[4, 5],
    )
    assert by_key[('control_active', ('d', 'w'), 'obstructed')] == dict(
        controls=['d', 'w'], kind='control_active', effect='obstructed', intervals=1, at=[6],
    )


def test_credited_progress_and_uncredited_crossing_reset_streak():
    ledger = ProgressLedger(None, prior_landmarks=('hall',))
    _obs(ledger, 1)
    ledger.record(_obs(ledger, 2, ('d',)), _review('unchanged', place='steps'))
    ledger.record(_obs(ledger, 3, ('d',)), _review('unchanged', place='steps'))
    assert ledger.context()['recent_non_progress']['intervals'] == 2

    # Credited crossing clears the streak.
    ledger.record(_obs(ledger, 4, ('w',)), _review('crossed', place='courtyard', milestone='reached courtyard'))
    assert 'recent_non_progress' not in ledger.context()

    # Fresh stagnation after progress starts at obs 5 only.
    ledger.record(_obs(ledger, 5, ('a',)), _review('unchanged', place='courtyard'))
    assert ledger.context()['recent_non_progress']['obs_range'] == [5, 5]
    assert ledger.context()['recent_non_progress']['intervals'] == 1

    # Uncredited revisit crossing (observed_passage=True) also breaks the streak.
    ledger.record(_obs(ledger, 6, ('s',)), _review('crossed', place='hall', revisit=-1, evidence='returned to hall'))
    assert ledger.history[-1].get('observed_passage') is True
    assert not ledger.history[-1]['credited']
    assert 'recent_non_progress' not in ledger.context()

    ledger.record(_obs(ledger, 7, ('d',)), _review('unchanged', place='hall', revisit=-1))
    rnp = ledger.context()['recent_non_progress']
    assert rnp['intervals'] == 1 and rnp['obs_range'] == [7, 7]


def test_player_takeover_breaks_streak_both_immediately_and_after_recording():
    ledger = ProgressLedger(None)
    _obs(ledger, 1)
    ledger.record(_obs(ledger, 2, ('d',)), _review('unchanged'))
    ledger.record(_obs(ledger, 3, ('d',)), _review('unchanged'))
    assert ledger.context()['recent_non_progress']['intervals'] == 2

    # Observe player takeover: even BEFORE record() runs, stale pre-takeover streak must not leak.
    human = dict(
        pointer_motion_ms=[],
        incomplete=False,
        actions=[dict(control='w', at_ms=10, duration_ms=300, continued=False, held=False)],
    )
    pair4 = _obs(ledger, 4, ('d',), player_actions=human)
    assert 'recent_non_progress' not in ledger.context()

    # Even if the mixed interval is reviewed as unchanged, it must not enter or bridge the streak.
    ledger.record(pair4, _review('unchanged'))
    assert 'recent_non_progress' not in ledger.context()

    # Subsequent pure-agent interval starts a new streak without crossing obs 4.
    ledger.record(_obs(ledger, 5, ('d',)), _review('unchanged'))
    rnp = ledger.context()['recent_non_progress']
    assert rnp['intervals'] == 1
    assert rnp['obs_range'] == [5, 5]


def test_measuring_phase_and_depletion_break_streak_even_without_recorded_reviews():
    now = [0.0]
    ledger = ProgressLedger(None, clock=lambda: now[0])
    _obs(ledger, 1)
    now[0] = 1.0
    ledger.record(_obs(ledger, 2, ('d',)), _review('unchanged'))
    now[0] = 2.0
    ledger.record(_obs(ledger, 3, ('d',)), _review('unchanged'))
    assert ledger.context()['recent_non_progress']['intervals'] == 2

    # Tactical combat phase calls observe(measuring=True) without recording EffectReview.
    now[0] = 3.0
    _obs(ledger, 4, ('mouse_left',), measuring=True)
    assert 'recent_non_progress' not in ledger.context()

    # Exiting combat at obs 5 must not resurrect pre-combat obs 2..3 streak.
    now[0] = 4.0
    pair5 = _obs(ledger, 5, ('w',), measuring=False)
    assert 'recent_non_progress' not in ledger.context()
    # pair5 spans measuring->non-measuring so event['measuring'] is True.
    ledger.record(pair5, _review('unchanged'))
    assert 'recent_non_progress' not in ledger.context()

    # Obs 6 starts a clean post-combat streak.
    now[0] = 5.0
    ledger.record(_obs(ledger, 6, ('w',)), _review('unchanged'))
    assert ledger.context()['recent_non_progress']['obs_range'] == [6, 6]

    # Verified local depletion also breaks earlier non-progress.
    now[0] = 6.0
    ledger.record_depletion(dict(before=1.0, after=0.85))
    assert 'recent_non_progress' not in ledger.context()


@pytest.mark.parametrize('breaker_effect', ['uncertain', 'maintenance', 'verified_action', 'objective_changed'])
def test_uncertain_and_non_navigation_effects_never_bridge_streak(breaker_effect):
    ledger = ProgressLedger(None)
    _obs(ledger, 1)
    ledger.record(_obs(ledger, 2, ('d',)), _review('unchanged'))
    ledger.record(_obs(ledger, 3, ('d',)), _review('unchanged'))
    ledger.record(_obs(ledger, 4, ('e',)), _review(breaker_effect))
    assert 'recent_non_progress' not in ledger.context()
    ledger.record(_obs(ledger, 5, ('d',)), _review('unchanged'))
    rnp = ledger.context()['recent_non_progress']
    assert rnp['intervals'] == 1 and rnp['obs_range'] == [5, 5]


def test_discontinuity_scope_change_unreviewed_gap_and_desktop_mode_do_not_fabricate_continuity():
    ledger = ProgressLedger(None)
    _obs(ledger, 1, route=_route())
    ledger.record(_obs(ledger, 2, ('d',), route=_route()), _review('unchanged'))
    ledger.record(_obs(ledger, 3, ('d',), route=_route()), _review('unchanged'))
    assert ledger.context()['recent_non_progress']['intervals'] == 2

    # Route discontinuity immediately breaks streak before recording.
    pair4 = _obs(ledger, 4, ('w',), route=_route(discontinuity=True))
    assert 'recent_non_progress' not in ledger.context()
    ledger.record(pair4, _review('unchanged'))
    assert 'recent_non_progress' not in ledger.context()
    ledger.record(_obs(ledger, 5, ('d',), route=_route()), _review('unchanged'))
    assert ledger.context()['recent_non_progress']['obs_range'] == [5, 5]

    # Unreviewed gap (obs 6 never recorded) prevents bridging obs 5 and obs 7.
    _obs(ledger, 6, ('d',), route=_route())
    ledger.record(_obs(ledger, 7, ('d',), route=_route()), _review('unchanged'))
    assert ledger.context()['recent_non_progress']['obs_range'] == [7, 7]
    assert ledger.context()['recent_non_progress']['intervals'] == 1

    # Scope change resets history and streak.
    _obs(ledger, 8, (), scope=(2,), route=_route())
    assert 'recent_non_progress' not in ledger.context()

    # Desktop (live=False) mode never emits live navigation recent_non_progress.
    _obs(ledger, 9, ('click',), scope=(3,), live=False)
    pair10 = _obs(ledger, 10, ('click',), scope=(3,), live=False)
    ledger.record(pair10, _review('unchanged'))
    assert 'recent_non_progress' not in ledger.context()


def test_long_diverse_streak_stays_compact_and_bounded():
    ledger = ProgressLedger(None)
    _obs(ledger, 1)
    combos = [
        ('w',), ('a',), ('s',), ('d',),
        ('w', 'a'), ('w', 'd'), ('s', 'a'), ('s', 'd'),
        ('move_relative',), ('w', 'move_relative'), ('a', 'move_relative'), ('d', 'move_relative'),
    ]
    for i in range(2, 30):
        keys = combos[(i - 2) % len(combos)]
        eff = 'view_only' if keys == ('move_relative',) else 'unchanged'
        ledger.record(_obs(ledger, i, keys), _review(eff))
    rnp = ledger.context()['recent_non_progress']
    # Bounded by history maxlen=24, group cap=8, index cap=4.
    assert rnp['intervals'] == 24
    assert len(rnp['by_controls']) == 8
    assert rnp['omitted_groups'] == 4
    assert all(len(a['at']) <= 4 for a in rnp['by_controls'])
    payload = json.dumps(rnp, ensure_ascii=False, separators=(',', ':'))
    assert len(payload.encode('utf-8')) < 1200


def test_late_pre_boundary_review_cannot_resurrect_streak_after_takeover_or_measuring():
    ledger = ProgressLedger(None)
    _obs(ledger, 1)
    ledger.record(_obs(ledger, 2, ('d',)), _review('unchanged'))
    pair3 = _obs(ledger, 3, ('d',))
    # Player takeover observed at obs 4 before obs 3's async review completes.
    _obs(ledger, 4, ('d',), player_assisted=True)
    ledger.record(pair3, _review('unchanged'))
    assert 'recent_non_progress' not in ledger.context()


def test_delayed_camera_check_records_camera_turn_without_mutating_dispatched_controls():
    ledger = ProgressLedger(None)
    _obs(ledger, 1, route=_route())
    _obs(ledger, 2, ('e',), route=_route())
    delayed = _obs(ledger, 3, ('move_relative',), route=_route(relative_counts=(180, 0)))
    assert delayed.delayed is not None and delayed.action.controls == ('e',)
    ledger.record(delayed, _review('unchanged'))
    rnp = ledger.context()['recent_non_progress']
    assert rnp['intervals'] == 1
    assert rnp['control_active_intervals'] == 1
    assert rnp['view_changes'] == {
        'view_only': 0,
        'camera_turns': 1,
        'last_camera_turn_at': 3,
        'mouse_dxy': [180, 0],
    }
    assert rnp['by_controls'] == [
        dict(controls=['e'], kind='control_active', effect='unchanged', intervals=1, at=[3])
    ]


def test_delayed_review_supersedes_immediate_unchanged_without_double_count_but_breaks_on_uncertain():
    # Immediate unchanged + delayed view_only for the same action: no double count, keeps continuity with obs 2.
    ledger = ProgressLedger(None)
    _obs(ledger, 1)
    ledger.record(_obs(ledger, 2, ('d',)), _review('unchanged'))
    immediate = _obs(ledger, 3, ('e',))
    ledger.record(immediate, _review('unchanged'))
    delayed = _obs(ledger, 4, ('move_relative',))
    assert delayed.delayed is not None and delayed.before.index == 2
    ledger.record(delayed, _review('view_only'))
    rnp = ledger.context()['recent_non_progress']
    assert rnp['intervals'] == 2
    assert rnp['obs_range'] == [2, 4]
    assert rnp['control_active_intervals'] == 2
    assert rnp['effects'] == {'unchanged': 1, 'view_only': 1}

    # If the immediate review was uncertain, never bridge across it to obs 2.
    ledger2 = ProgressLedger(None)
    _obs(ledger2, 1)
    ledger2.record(_obs(ledger2, 2, ('d',)), _review('unchanged'))
    ledger2.record(_obs(ledger2, 3, ('e',)), _review('uncertain'))
    ledger2.record(_obs(ledger2, 4, ('move_relative',)), _review('unchanged'))
    rnp2 = ledger2.context()['recent_non_progress']
    assert rnp2['intervals'] == 1
    assert rnp2['obs_range'] == [4, 4]
