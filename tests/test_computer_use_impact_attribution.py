"""Per-impact intervention attribution regressions (real-log reproductions and synthetic boundary probes)."""
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording_types import Edge
from src.computer_use.realtime.impact import TimingProposal
from src.computer_use.realtime.move_clock import GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss


def _propose(evidence, horizon=200):
    phases = [dict(anchor=11, lead_ms=horizon)] if horizon else []
    return TimingProposal.model_validate(propose_timing(evidence.model_dump(), phases))


def _eval_probe(edges, *, guard=None, player=None, prior_loss=None, **trial_updates):
    plan = guard or GuardPlan(control='x', hold_ms=220, earliest_ms=200, latest_ms=40)
    parent_key = 'a' * 32
    trial = dict(
        frame=10, policy=1, control='x', companion=plan.companion, reason='timed_guard',
        state='active', presses={'x': 1}, move=3, sample_ms=830, predicted_ms=1010,
        lead_ms=110, impact_key=parent_key,
    )
    trial.update(trial_updates)
    sample = NS(segment=1, ms=1060, loss=Loss(20, 1000, 1060, .7, .4))
    frames = [NS(segment=1, ms=100, loss=None)]
    if prior_loss is not None:
        frames.append(NS(segment=1, ms=prior_loss.confirmed_ms, loss=prior_loss))
    frames.append(sample)
    ep = NS(frames=frames, short=NS(history=[trial]), player_trace=player, edges=edges, ages=[20])
    evidence = capture_intervention(ep, sample, plan)
    timing = _propose(evidence, horizon=200)
    parent = timing.model_copy(update={'evidence': evidence.model_copy(update={'key': parent_key, 'parent_key': None})})
    clock = MoveClock([])
    studies = [
        Study(frame=9, at_ms=700, tested=1, passes=1, candidates=[], timing=parent),
        Study(frame=sample.loss.frame, at_ms=sample.loss.at_ms, tested=1, passes=1, candidates=[], timing=timing),
    ]
    clock._subject_scores(21, 1060, 1, (), studies)
    return evidence, timing, (parent_key not in clock.proposals)


def _edge(ms, key='x', down=True, frame=10, origin='reflex:timed_guard', policy=1, transferred=False):
    return Edge(ms, policy, key, down, 0, 0, frame if down else None, transferred, origin)


def test_r165_single_late_press_not_double_counted_on_next_drop():
    guard = GuardPlan(control='mouse_right', hold_ms=300, earliest_ms=180, latest_ms=50)
    seg_start = NS(loss=None, ms=209733, segment=79)
    first_sample = NS(loss=Loss(12002, 214966, 215000, .9625, .85), ms=215000, segment=79)
    second_sample = NS(loss=Loss(12059, 215983, 216024, .85, .725), ms=216024, segment=79)
    trial = dict(
        frame=11998, reason='timed_guard', move=91, sample_ms=214905, predicted_ms=215033,
        control='mouse_right', policy=67, companion=None, lead_ms=66,
        state='active', presses={'mouse_right': 1},
    )
    edges_first = [
        Edge(214578, 67, 'w', True, 0, 0, None, False, 'keys'),
        Edge(214978, 67, 'w', False, 0, 0, None, False, 'keys'),
        Edge(214981, 67, 'mouse_right', True, 0, 0, 11998, False, 'reflex:timed_guard'),
    ]
    ep1 = NS(frames=[seg_start, first_sample], edges=edges_first, ages=[16.0],
             player_trace=None, short=NS(history=[trial]))
    first = capture_intervention(ep1, first_sample, guard)
    assert first.press_lead_ms == -15 and first.release_lead_ms is None and not first.overlap
    assert first.predicted_move == 91 and first.predicted_frame == 11998 and first.predicted_error_ms == -67
    assert _propose(first, 350).finding == 'late'

    edges_second = edges_first + [
        Edge(215277, 67, 'mouse_right', False, 0, 0, None, False, 'reflex:timed_guard'),
        Edge(215280, 67, 'w', True, 0, 0, None, False, 'keys'),
    ]
    ep2 = NS(frames=[seg_start, first_sample, second_sample], edges=edges_second, ages=[35.0],
             player_trace=None, short=NS(history=[trial]))
    second = capture_intervention(ep2, second_sample, guard)
    assert second.gap_ms == 1017 and second.press_lead_ms is None and second.release_lead_ms is None
    assert not second.overlap and second.predicted_frame is None and second.predicted_move is None
    assert second.parent_key is None and second.predicted_error_ms is None and second.previous_request_ms is None
    assert _propose(second, 350).finding == 'no_press'


def test_r166_prediction_causality_vs_valid_combo():
    guard = GuardPlan(control='mouse_right', hold_ms=240, earliest_ms=320, latest_ms=135)
    parent = 'c' * 32
    seg = NS(loss=None, ms=61594, segment=28)
    drop1 = NS(loss=Loss(3364, 61844, 61878, .6875, .55), ms=61878, segment=28)
    drop2 = NS(loss=Loss(3396, 62444, 62477, .55, .4125), ms=62477, segment=28)
    drop3 = NS(loss=Loss(3441, 63261, 63312, .4125, .125), ms=63312, segment=28)
    r166_trial = dict(
        frame=3385, reason='timed_guard', move=103, impact_key=parent, sample_ms=62263,
        predicted_ms=62667, control='mouse_right', policy=19, companion=None, lead_ms=157,
        state='finished', presses={'mouse_right': 1},
    )
    r166_edges = [
        Edge(61798, 18, 'mouse_right', True, 0, 0, None, False, 'chunk'),
        Edge(62030, 18, 'mouse_right', False, 0, 0, None, False, 'chunk'),
        Edge(62055, 18, 'd', True, 0, 0, None, False, 'chunk'),
        Edge(62118, 18, 'shift', True, 0, 0, None, False, 'chunk'),
        Edge(62521, 19, 'd', False, 0, 0, None, False, 'chunk'),
        Edge(62532, 19, 'shift', False, 0, 0, None, False, 'chunk'),
        Edge(62534, 19, 'mouse_right', True, 0, 0, 3385, False, 'reflex:timed_guard'),
        Edge(62762, 19, 'mouse_right', False, 0, 0, None, False, 'reflex:timed_guard'),
        Edge(62769, 19, 'a', True, 0, 0, None, False, 'chunk'),
        Edge(63172, 19, 'a', False, 0, 0, None, False, 'chunk'),
        Edge(63245, 19, 'mouse_left', True, 0, 0, None, False, 'chunk'),
        Edge(63265, 19, 'mouse_left', False, 0, 0, None, False, 'chunk'),
    ]
    ep_r166 = NS(frames=[seg, drop1, drop2, drop3], edges=r166_edges, ages=[22.0],
                 player_trace=None, short=NS(history=[r166_trial]))
    ev3 = capture_intervention(ep_r166, drop3, guard)
    assert ev3.press_lead_ms == 727 and ev3.release_lead_ms == 499 and ev3.overlap
    assert ev3.predicted_frame is None and ev3.predicted_move is None and ev3.parent_key is None
    assert ev3.predicted_error_ms is None and ev3.previous_request_ms is None

    # Synthetic quiet variant: even without intervening keys, 594ms-off forecast must not supersede parent_key.
    quiet_edges = [e for e in r166_edges if e.ms <= 62762]
    ep_quiet = NS(frames=[seg, drop1, drop2, drop3], edges=quiet_edges, ages=[22.0],
                  player_trace=None, short=NS(history=[r166_trial]))
    ev_quiet = capture_intervention(ep_quiet, drop3, guard)
    assert ev_quiet.parent_key is None and ev_quiet.predicted_frame is None

    # Synthetic valid combo: forecast before drop2 accurately targeting drop3 (+61ms) is preserved.
    combo_trial = dict(r166_trial, predicted_ms=63200)
    ep_combo = NS(
        frames=[seg, drop1, drop2, drop3],
        edges=[Edge(63050, 19, 'mouse_right', True, 0, 0, 3385, False, 'reflex:timed_guard')],
        ages=[22.0], player_trace=None, short=NS(history=[combo_trial]),
    )
    ev_combo = capture_intervention(ep_combo, drop3, guard)
    assert ev_combo.press_lead_ms == 211 and not ev_combo.overlap
    assert ev_combo.predicted_frame == 3385 and ev_combo.parent_key == parent and ev_combo.predicted_error_ms == 61


def test_primary_vs_fallback_controls_isolation():
    guard = GuardPlan(control='x', hold_ms=220, earliest_ms=200, latest_ms=40,
                      fallback={'control': 'z', 'hold_ms': 200})

    # Fallback key preempted within 40ms grace must neither count as primary release nor overlap.
    ev_rel, timing_rel, superseded_rel = _eval_probe(
        [_edge(820, 'z', frame=None, origin='chunk'), _edge(900), _edge(920, 'z', False, origin='chunk')],
        guard=guard,
    )
    assert ev_rel.press_lead_ms == 100 and ev_rel.release_lead_ms is None and not ev_rel.overlap
    assert timing_rel.finding == 'overlap_with_drop' and superseded_rel

    # Fallback key newly pressed while primary is held IS an overlapping non-observed control.
    ev_ov, timing_ov, superseded_ov = _eval_probe(
        [_edge(900), _edge(970, 'z', frame=None, origin='chunk')],
        guard=guard,
    )
    assert ev_ov.press_lead_ms == 100 and ev_ov.release_lead_ms is None and ev_ov.overlap
    assert timing_ov.finding == 'shared_or_confounded' and not superseded_ov


def test_player_interference_on_drop_and_carried_hold_before_repress():
    # Player key on drop (988..1005) before late agent press (1020) must mark overlap and block superseding.
    player = PlayerTimeline(['z'])
    player.sample(
        {'available': True, 'events': [{'source': 'player', 'control': 'z', 'at_ms': t, 'down': d}
                                       for t, d in ((988, True), (1005, False))]},
        1060,
    )
    ev_h, timing_h, superseded_h = _eval_probe([_edge(1020)], player=player)
    assert ev_h.press_lead_ms == -20 and ev_h.overlap
    assert timing_h.finding == 'shared_or_confounded' and not superseded_h

    # Player takeover (transferred=True) on drop before late agent press also marks overlap.
    ev_tr, timing_tr, superseded_tr = _eval_probe(
        [_edge(1005, 'z', down=False, frame=None, origin='transferred', transferred=True), _edge(1020)],
    )
    assert ev_tr.press_lead_ms == -20 and ev_tr.overlap and timing_tr.finding == 'shared_or_confounded'
    assert not superseded_tr

    # Carried-over hold covering drop (810..1010) cannot be erased by a post-drop repress at 1020.
    ev_carry, timing_carry, superseded_carry = _eval_probe(
        [_edge(810, frame=None, origin='chunk'), _edge(1010, down=False), _edge(1020)],
        prior_loss=Loss(12, 850, 880, .9, .7),
    )
    assert ev_carry.press_lead_ms == 190 and ev_carry.release_lead_ms == -10 and ev_carry.overlap
    assert ev_carry.predicted_frame is None and ev_carry.parent_key is None
    assert timing_carry.finding == 'shared_or_confounded' and not superseded_carry

    # Same key released before current drop (950 < 1000) then freshly repressed (970) -> clean new experiment.
    ev_fresh, timing_fresh, _ = _eval_probe(
        [_edge(810, frame=None, origin='chunk'), _edge(950, down=False), _edge(970, frame=None, origin='chunk')],
        prior_loss=Loss(12, 850, 880, .9, .7),
    )
    assert ev_fresh.press_lead_ms == 30 and ev_fresh.release_lead_ms is None and not ev_fresh.overlap
    assert timing_fresh.finding == 'overlap_with_drop'

    # Single drop with long continuous hold (>2300ms) in same segment without prior drop -> preserved as clean hold.
    guard = GuardPlan(control='mouse_right', hold_ms=500, earliest_ms=300, latest_ms=60)
    seg = NS(loss=None, ms=100, segment=1)
    late_drop = NS(loss=Loss(80, 3000, 3040, .9, .8), ms=3040, segment=1)
    ep_long = NS(frames=[seg, late_drop], edges=[Edge(500, 1, 'mouse_right', True, 0, 0)],
                 ages=[12.0], player_trace=None, short=NS(history=[]))
    ev_long = capture_intervention(ep_long, late_drop, guard)
    assert ev_long.press_lead_ms == 2500 and ev_long.release_lead_ms is None and not ev_long.overlap


def test_prediction_origin_ordering_incomplete_chord_and_ambiguity():
    # Baseline control supersedes parent.
    ev_ok, timing_ok, superseded_ok = _eval_probe([_edge(900)])
    assert ev_ok.press_lead_ms == 100 and not ev_ok.overlap and ev_ok.predicted_frame == 10
    assert timing_ok.finding == 'overlap_with_drop' and superseded_ok

    # Incomplete chord preserves press and finding, never supersedes parent_key.
    chord_plan = GuardPlan(control='x', companion='v', hold_ms=220, earliest_ms=200, latest_ms=40)
    ev_inc, timing_inc, superseded_inc = _eval_probe([_edge(900)], guard=chord_plan)
    assert ev_inc.press_lead_ms == 100 and ev_inc.missing_companion and not ev_inc.overlap
    assert ev_inc.parent_key is None and timing_inc.finding == 'incomplete_chord' and not superseded_inc

    # Different reflex sharing the same prediction_frame (e.g. confirmed_loss) must not match timed_guard.
    ev_ref, timing_ref, superseded_ref = _eval_probe(
        [_edge(900, origin='reflex:confirmed_loss')], state='stale', presses={},
    )
    assert ev_ref.press_lead_ms == 100 and ev_ref.predicted_frame is None and ev_ref.parent_key is None
    assert timing_ref.finding == 'overlap_with_drop' and not superseded_ref

    # Forecast sampled after actual key-down (930 > 900) is causally impossible.
    ev_after, _, superseded_after = _eval_probe([_edge(900)], sample_ms=930)
    assert ev_after.press_lead_ms == 100 and ev_after.predicted_frame is None and ev_after.parent_key is None
    assert not superseded_after

    # Forecast at/after drop frame is causally impossible.
    ev_post, _, superseded_post = _eval_probe([_edge(1020, frame=22)], frame=22, sample_ms=1010, predicted_ms=1100)
    assert ev_post.press_lead_ms == -20 and ev_post.predicted_frame is None and not superseded_post

    # Pre-previous forecast whose predicted contact is closer to previous than to current drop is not verified.
    ev_ambig, _, superseded_ambig = _eval_probe(
        [_edge(910)], prior_loss=Loss(12, 850, 880, .9, .7), sample_ms=800, predicted_ms=890,
    )
    assert ev_ambig.press_lead_ms == 90 and ev_ambig.predicted_frame is None and not superseded_ambig


def test_event_order_same_ms_chord_coexistence_and_boundaries():
    chord_plan = GuardPlan(control='x', companion='v', hold_ms=220, earliest_ms=200, latest_ms=40)

    # Same-ms primary UP before primary DOWN must not be misread as releasing the new press.
    ev_rep, timing_rep, superseded_rep = _eval_probe(
        [_edge(720, frame=None, origin='chunk'), _edge(900, down=False), _edge(900)],
    )
    assert ev_rep.press_lead_ms == 100 and ev_rep.release_lead_ms is None and not ev_rep.overlap
    assert timing_rep.finding == 'overlap_with_drop' and superseded_rep

    # Companion released at the exact same ms right before primary press -> never coexisted.
    ev_up, timing_up, superseded_up = _eval_probe(
        [_edge(870, 'v'), _edge(900, 'v', False), _edge(900)], guard=chord_plan,
    )
    assert ev_up.press_lead_ms == 100 and ev_up.release_lead_ms is None and ev_up.missing_companion
    assert timing_up.finding == 'incomplete_chord' and not superseded_up

    # Unrelated prior primary release while companion stays held must NOT break the new chord.
    ev_retrig, timing_retrig, superseded_retrig = _eval_probe(
        [_edge(720, frame=None, origin='chunk'), _edge(890, 'v'), _edge(893, down=False), _edge(900)],
        guard=chord_plan,
    )
    assert ev_retrig.press_lead_ms == 100 and ev_retrig.release_lead_ms is None
    assert not ev_retrig.missing_companion and not ev_retrig.overlap
    assert timing_retrig.finding == 'overlap_with_drop' and superseded_retrig

    # Clean chord passes and supersedes parent.
    ev_clean, timing_clean, superseded_clean = _eval_probe(
        [_edge(890, 'v'), _edge(900)], guard=chord_plan, presses={'x': 1, 'v': 1},
    )
    assert ev_clean.press_lead_ms == 100 and ev_clean.release_lead_ms is None
    assert not ev_clean.missing_companion and not ev_clean.overlap
    assert timing_clean.finding == 'overlap_with_drop' and superseded_clean

    # Straddling chord across previous.confirmed_ms (companion at 878 <= 880, control at 882 > 880).
    ev_strad, _, _ = _eval_probe(
        [_edge(878, 'v'), _edge(882)], guard=chord_plan, prior_loss=Loss(12, 850, 880, .9, .7),
    )
    assert ev_strad.press_lead_ms == 118 and not ev_strad.missing_companion and not ev_strad.overlap


def test_rapid_overlapping_confirmations_and_discontinuity_isolation():
    guard = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60)
    seg = NS(loss=None, ms=900, segment=1)
    d1 = NS(loss=Loss(10, 1000, 1080, .9, .8), ms=1080, segment=1)
    d2 = NS(loss=Loss(12, 1050, 1110, .8, .7), ms=1110, segment=1)
    d3 = NS(loss=Loss(15, 1130, 1170, .7, .6), ms=1170, segment=1)

    # Press at 1060 fell inside d1 confirmation (1080) and after d2.at_ms (1050) -> not attributed to d2.
    ep_rapid = NS(frames=[seg, d1, d2], edges=[Edge(1060, 1, 'mouse_right', True, 0, 0)],
                  ages=[10.0], player_trace=None, short=NS(history=[]))
    assert capture_intervention(ep_rapid, d2, guard).press_lead_ms is None

    # Reaction emitted after d1 confirmation (1090 > 1080) belongs to d2; after release at 1120 not reused on d3.
    rapid_edges = [
        Edge(1060, 1, 'mouse_right', True, 0, 0),
        Edge(1075, 1, 'mouse_right', False, 0, 0),
        Edge(1090, 1, 'mouse_right', True, 0, 0),
        Edge(1120, 1, 'mouse_right', False, 0, 0),
    ]
    ep_d2 = NS(frames=[seg, d1, d2], edges=rapid_edges[:3], ages=[10.0], player_trace=None, short=NS(history=[]))
    assert capture_intervention(ep_d2, d2, guard).press_lead_ms == -40
    ep_d3 = NS(frames=[seg, d1, d2, d3], edges=rapid_edges, ages=[10.0], player_trace=None, short=NS(history=[]))
    assert capture_intervention(ep_d3, d3, guard).press_lead_ms is None

    # Rapid drop with start > at still checks [at, confirmed_ms] via real read() for human intervention.
    player = PlayerTimeline(['z'])
    player.sample(
        dict(available=True, events=[dict(source='player', control='z', at_ms=t, down=d)
                                     for t, d in ((1055, True), (1070, False))]),
        1110,
    )
    seen_window = []
    real_read = player.read

    def spy_read(start_ms, end_ms, *, limit=16):
        seen_window.append((start_ms, end_ms))
        return real_read(start_ms, end_ms, limit=limit)

    ep_human = NS(
        frames=[seg, d1, d2], edges=[], ages=[10.0], short=NS(history=[]),
        player_trace=NS(read=spy_read),
    )
    assert capture_intervention(ep_human, d2, guard).overlap and seen_window == [(1050, 1110)]

    # Discontinuity isolates previous segment drops and released edges, while keeping active physical holds visible.
    seg2_start = NS(loss=None, ms=2000, segment=2)
    seg2_drop = NS(loss=Loss(50, 2200, 2240, .8, .7), ms=2240, segment=2)
    cut_frames = [seg, d1, seg2_start, seg2_drop]
    ep_cut = NS(frames=cut_frames, edges=[Edge(1060, 1, 'mouse_right', True, 0, 0), Edge(1200, 1, 'mouse_right', False, 0, 0)],
                ages=[10.0], player_trace=None, short=NS(history=[]))
    ev_cut = capture_intervention(ep_cut, seg2_drop, guard)
    assert ev_cut.gap_ms is None and ev_cut.press_lead_ms is None and not ev_cut.overlap
    ep_held = NS(frames=cut_frames, edges=[Edge(1060, 1, 'mouse_right', True, 0, 0)],
                 ages=[10.0], player_trace=None, short=NS(history=[]))
    ev_held = capture_intervention(ep_held, seg2_drop, guard)
    assert ev_held.gap_ms is None and ev_held.press_lead_ms == 1140 and ev_held.overlap and ev_held.parent_key is None


def test_player_timeline_lag_yield_and_partial_prediction_record():
    def _timeline(through, events=()):
        trace = PlayerTimeline(['x', 'z'])
        trace.sample(dict(available=True, events=list(events)), through)
        return trace

    # Caught-up quiet timeline and caught-up late press both allow verified supersession.
    ev_q, timing_q, sup_q = _eval_probe([_edge(900)], player=_timeline(1060))
    assert ev_q.press_lead_ms == 100 and not ev_q.overlap and timing_q.finding == 'overlap_with_drop' and sup_q
    ev_l, timing_l, sup_l = _eval_probe([_edge(1020)], player=_timeline(1060))
    assert ev_l.press_lead_ms == -20 and not ev_l.overlap and timing_l.finding == 'late' and sup_l

    # Lagging timeline (before drop, before confirmation, before late press, or with no press) retains uncertainty.
    for through, stamp, expected_lead in ((985, 900, 100), (1059, 900, 100), (1010, 1020, -20)):
        ev, timing, sup = _eval_probe([_edge(stamp)], player=_timeline(through))
        assert ev.press_lead_ms == expected_lead and ev.overlap
        assert timing.finding == 'shared_or_confounded' and not sup
    ev_np, timing_np, sup_np = _eval_probe([], player=_timeline(1000))
    assert ev_np.press_lead_ms is None and ev_np.overlap
    assert timing_np.finding == 'shared_or_confounded' and not sup_np

    # Explicit yield/occupancy conflict cannot be treated as an isolated clean trial, while preserving actual press.
    ev_y, timing_y, sup_y = _eval_probe([_edge(900)], player=_timeline(1060), yielded={'x': 'occupied'})
    assert ev_y.press_lead_ms == 100 and ev_y.overlap and ev_y.predicted_frame == 10
    assert ev_y.parent_key is None and timing_y.finding == 'shared_or_confounded' and not sup_y

    # Partial prediction record (missing origin/sample_ms/state/presses): keep descriptive error, block supersession.
    ev_p, timing_p, sup_p = _eval_probe(
        [_edge(900, origin=None)],
        player=_timeline(1060),
        sample_ms=None, state=None, presses=None,
    )
    assert ev_p.press_lead_ms == 100 and not ev_p.overlap
    assert ev_p.predicted_frame == 10 and ev_p.predicted_error_ms == -10
    assert ev_p.parent_key is None and timing_p.finding == 'overlap_with_drop' and not sup_p


def test_r166_022416_f2593_real_log_confounded_with_descriptive_error():
    # Official receipt c2453ea7d8f341bfbb3f10ffc4c0f6b8: horizon_ms=150, lead_ms=78, hold_ms=260,
    # first_press_delay_ms=77; confirmation-time guard=240/180/50, reaction_ms=49.
    guard = GuardPlan(control='mouse_right', hold_ms=240, earliest_ms=180, latest_ms=50)
    seg = NS(loss=None, ms=44000, segment=3)
    sample = NS(loss=Loss(2593, 45332, 45365, .5375, .4125), ms=45365, segment=3)
    trial = dict(
        frame=2573, policy=18, reason='timed_guard', state='finished', move=100,
        control='mouse_right', companion=None, hold_ms=260, sample_ms=44965,
        predicted_ms=45115, lead_ms=78, first_press_delay_ms=77, presses={'mouse_right': 1},
    )
    edges = [
        Edge(45042, 18, 'mouse_right', True, 0, 0, 2573, False, 'reflex:timed_guard'),
        Edge(45304, 19, 'mouse_right', False, 0, 0, None, False, 'reflex:timed_guard'),
        Edge(45310, 19, 'd', True, 0, 0, None, False, 'chunk'),
    ]
    trace = PlayerTimeline(['mouse_right', 'd'])
    trace.sample(dict(available=True, events=[]), 45365)
    ep = NS(frames=[seg, sample], edges=edges, ages=[49.0], player_trace=trace, short=NS(history=[trial]))
    ev = capture_intervention(ep, sample, guard)
    assert ev.reaction_ms == 49 and ev.press_lead_ms == 290 and ev.release_lead_ms == 28 and ev.overlap
    assert ev.predicted_frame == 2573 and ev.predicted_move == 100 and ev.predicted_error_ms == 217
    assert ev.previous_request_ms == 78 and ev.parent_key is None
    assert _propose(ev, 350).finding == 'shared_or_confounded'
