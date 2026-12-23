"""Regression tests for cross-segment physically held keys, interference, truncation, and handoff."""
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording_types import Edge
from src.computer_use.realtime.impact import ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import GuardPlan, MoveClock
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss

PARENT_KEY = 'a' * 32


def _timing(ev, *, horizon: int = 0) -> TimingProposal:
    phases = [dict(anchor=1050, lead_ms=horizon)] if horizon else []
    return TimingProposal.model_validate(propose_timing(ev.model_dump(), phases))


def _superseded(ev, *, parent_window: ResponseWindow) -> bool:
    child_timing = _timing(ev, horizon=200)
    parent_ev = ev.model_copy(update={'key': PARENT_KEY, 'parent_key': None, 'response': parent_window})
    parent_timing = child_timing.model_copy(update={'evidence': parent_ev})
    studies = [
        Study(frame=500, at_ms=500, tested=1, passes=1, candidates=[], timing=parent_timing),
        Study(frame=1300, at_ms=1300, tested=1, passes=1, candidates=[], timing=child_timing),
    ]
    clock = MoveClock([])
    clock._subject_scores(1301, 1330, 1, (), studies)
    return PARENT_KEY not in clock.proposals


def _trial_event(
    *, frame: int, sample_ms: int, predicted_ms: int, control: str = 'j', companion: str | None = None,
    policy: int = 2, hold_ms: int = 300, earliest_ms: int = 160, latest_ms: int = 60, lead_ms: int = 110,
) -> dict:
    presses = {control: 1} | ({companion: 1} if companion else {})
    return dict(
        reason='timed_guard', state='finished', frame=frame, sample_ms=sample_ms, predicted_ms=predicted_ms,
        move=1, policy=policy, control=control, companion=companion, hold_ms=hold_ms,
        earliest_ms=earliest_ms, latest_ms=latest_ms, lead_ms=lead_ms, impact_key=PARENT_KEY,
        presses=presses, primary_presses={control: 1}, primary_beats=[0], primary_yielded=[],
    )


def test_r189_real_log_cross_segment_held_target_key_three_impacts():
    """Exact R189 timeline: ctrl held across two visual gaps with d co-held must not be reported as no_press."""
    guard_first = GuardPlan(control='ctrl', hold_ms=480, earliest_ms=430, latest_ms=80)
    guard_third = GuardPlan(control='ctrl', hold_ms=350, earliest_ms=420, latest_ms=80)

    seg1 = NS(loss=None, ms=95000, segment=10)
    seg2 = NS(loss=None, ms=98147, segment=11)
    f5379 = NS(loss=Loss(5379, 98262, 98379, .85, .72), ms=98379, segment=11)
    f5392 = NS(loss=Loss(5392, 98496, 98580, .72, .60), ms=98580, segment=11)
    seg3 = NS(loss=None, ms=103346, segment=12)
    f5676 = NS(loss=Loss(5676, 103696, 103862, .60, .48), ms=103862, segment=12)

    edges = [
        Edge(96467, 31, 'd', True, 0, 0, None, False, 'keys'),
        Edge(96476, 31, 'ctrl', True, 0, 0, None, False, 'keys'),
        Edge(98894, 32, 'ctrl', False, 0, 0, None, False, 'keys'),
        Edge(99553, 32, 'd', False, 0, 0, None, False, 'keys'),
        Edge(101518, 33, 'd', True, 0, 0, None, False, 'shared'),
        Edge(101528, 33, 'ctrl', True, 0, 0, None, False, 'keys'),
        Edge(103714, 33, 'ctrl', False, 0, 0, None, False, 'keys'),
        Edge(103724, 33, 'd', False, 0, 0, None, False, 'shared'),
    ]

    ep1 = NS(frames=[seg1, seg2, f5379], edges=edges, ages=[16.0], player_trace=None, short=NS(history=[]), inputs_truncated=False)
    ev1 = capture_intervention(ep1, f5379, guard_first)
    assert ev1.press_lead_ms == 1786 and ev1.release_lead_ms is None and ev1.overlap
    assert ev1.predicted_frame is None and ev1.parent_key is None and ev1.gap_ms is None
    assert _timing(ev1).finding == 'shared_or_confounded'

    ep2 = NS(frames=[seg1, seg2, f5379, f5392], edges=edges, ages=[16.0], player_trace=None, short=NS(history=[]), inputs_truncated=False)
    ev2 = capture_intervention(ep2, f5392, guard_first)
    assert ev2.press_lead_ms == 2020 and ev2.release_lead_ms is None and ev2.overlap
    assert ev2.predicted_frame is None and ev2.parent_key is None and ev2.gap_ms == 234
    assert _timing(ev2).finding == 'shared_or_confounded'

    ep3 = NS(frames=[seg1, seg2, f5379, f5392, seg3, f5676], edges=edges, ages=[16.0], player_trace=None, short=NS(history=[]), inputs_truncated=False)
    ev3 = capture_intervention(ep3, f5676, guard_third)
    assert ev3.press_lead_ms == 2168 and ev3.release_lead_ms == -18 and ev3.overlap
    assert ev3.predicted_frame is None and ev3.parent_key is None and ev3.gap_ms is None
    assert _timing(ev3).finding == 'shared_or_confounded'


def test_old_segment_trial_prediction_and_parent_never_migrate_across_gap():
    """An expired pre-segment timed_guard held across a visual gap stays confounded without migrating prediction/parent."""
    guard = GuardPlan(control='j', hold_ms=300, earliest_ms=160, latest_ms=60)
    win = ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    seg1 = NS(loss=None, ms=100, segment=1)
    prior = NS(loss=Loss(500, 500, 530, .9, .8), ms=530, segment=1)
    seg2 = NS(loss=None, ms=1220, segment=2)
    drop = NS(loss=Loss(1300, 1300, 1330, .8, .65), ms=1330, segment=2)

    old_trial = _trial_event(frame=1080, sample_ms=1080, predicted_ms=1300, control='j', policy=1)
    edges = [Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard')]
    ep = NS(
        frames=[seg1, prior, seg2, drop], edges=edges, ages=[12.0],
        player_trace=None, short=NS(history=[old_trial]), inputs_truncated=False,
    )
    ev = capture_intervention(ep, drop, guard)
    assert ev.gap_ms is None and ev.press_lead_ms == 109 and ev.release_lead_ms is None and ev.overlap
    assert ev.predicted_frame is None and ev.parent_key is None and ev.predicted_error_ms is None
    assert _timing(ev).finding == 'shared_or_confounded' and not _superseded(ev, parent_window=win)


def test_truly_unpressed_and_other_key_held_without_target_press_remain_no_press():
    """Truly unpressed drops and drops where only an unrelated movement key is held keep no_press semantics."""
    guard = GuardPlan(control='ctrl', hold_ms=360, earliest_ms=520, latest_ms=140)
    seg1 = NS(loss=None, ms=100, segment=1)
    seg2 = NS(loss=None, ms=900, segment=2)
    drop = NS(loss=Loss(1300, 1300, 1330, .8, .65), ms=1330, segment=2)

    ep_empty = NS(frames=[seg1, seg2, drop], edges=[], ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False)
    ev_empty = capture_intervention(ep_empty, drop, guard)
    assert ev_empty.press_lead_ms is None and not ev_empty.overlap and _timing(ev_empty).finding == 'no_press'

    # Movement key 's' held across the gap while target 'ctrl' was never pressed -> still no_press.
    ep_move = NS(
        frames=[seg1, seg2, drop], edges=[Edge(600, 1, 's', True, 0, 0, None, False, 'keys')],
        ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False,
    )
    ev_move = capture_intervention(ep_move, drop, guard)
    assert ev_move.press_lead_ms is None and not ev_move.overlap and _timing(ev_move).finding == 'no_press'

    # Pre-segment target hold released strictly before the drop and never repressed -> no_press.
    ep_rel = NS(
        frames=[seg1, seg2, drop],
        edges=[Edge(600, 1, 'ctrl', True, 0, 0, None, False, 'keys'), Edge(1100, 1, 'ctrl', False, 0, 0, None, False, 'keys')],
        ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False,
    )
    ev_rel = capture_intervention(ep_rel, drop, guard)
    assert ev_rel.press_lead_ms is None and not ev_rel.overlap and _timing(ev_rel).finding == 'no_press'


def test_cross_segment_release_then_independent_repress_including_same_ms():
    """Releasing a cross-segment hold before a fresh new-segment press preserves clean independent trial semantics."""
    guard = GuardPlan(control='j', hold_ms=300, earliest_ms=160, latest_ms=60)
    win = ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    seg1 = NS(loss=None, ms=100, segment=1)
    seg2 = NS(loss=None, ms=950, segment=2)
    drop = NS(loss=Loss(1300, 1300, 1330, .8, .65), ms=1330, segment=2)
    trial = _trial_event(frame=1080, sample_ms=1080, predicted_ms=1300, control='j', policy=2)

    # Released at 1020 then freshly pressed at 1191 -> clean trial.
    edges_sep = [
        Edge(600, 1, 'j', True, 0, 0, None, False, 'keys'),
        Edge(1020, 1, 'j', False, 0, 0, None, False, 'keys'),
        Edge(1191, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
    ]
    ep_sep = NS(frames=[seg1, seg2, drop], edges=edges_sep, ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False)
    ev_sep = capture_intervention(ep_sep, drop, guard)
    assert ev_sep.press_lead_ms == 109 and ev_sep.release_lead_ms is None and not ev_sep.overlap
    assert ev_sep.parent_key == PARENT_KEY and _timing(ev_sep).finding == 'overlap_with_drop'
    assert _superseded(ev_sep, parent_window=win)

    # Same-ms release right before fresh press at 1191 -> clean trial, release not miscounted.
    edges_same = [
        Edge(600, 1, 'j', True, 0, 0, None, False, 'keys'),
        Edge(1191, 1, 'j', False, 0, 0, None, False, 'keys'),
        Edge(1191, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
    ]
    ep_same = NS(frames=[seg1, seg2, drop], edges=edges_same, ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False)
    ev_same = capture_intervention(ep_same, drop, guard)
    assert ev_same.press_lead_ms == 109 and ev_same.release_lead_ms is None and not ev_same.overlap
    assert ev_same.parent_key == PARENT_KEY and _superseded(ev_same, parent_window=win)

    # Same-ms release at exact drop ms=1300 with NO repress -> still covers drop from pre-segment hold!
    edges_at_rel = [
        Edge(600, 1, 'j', True, 0, 0, None, False, 'keys'),
        Edge(1300, 1, 'j', False, 0, 0, None, False, 'keys'),
    ]
    ep_at_rel = NS(frames=[seg1, seg2, drop], edges=edges_at_rel, ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False)
    ev_at_rel = capture_intervention(ep_at_rel, drop, guard)
    assert ev_at_rel.press_lead_ms == 700 and ev_at_rel.release_lead_ms == 0 and ev_at_rel.overlap
    assert _timing(ev_at_rel).finding == 'shared_or_confounded'

    # Cross-segment hold covering drop (600..1310) cannot be erased by a post-drop timed_guard repress at 1320.
    edges_post = [
        Edge(600, 1, 'j', True, 0, 0, None, False, 'keys'),
        Edge(1310, 1, 'j', False, 0, 0, None, False, 'keys'),
        Edge(1320, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
    ]
    ep_post = NS(frames=[seg1, seg2, drop], edges=edges_post, ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False)
    ev_post = capture_intervention(ep_post, drop, guard)
    assert ev_post.press_lead_ms == 700 and ev_post.release_lead_ms == -10 and ev_post.overlap
    assert ev_post.predicted_frame is None and ev_post.parent_key is None and not _superseded(ev_post, parent_window=win)


def test_cross_segment_other_key_and_companion_interference():
    """Another key or companion held across the segment gap interferes unless released cleanly before/within grace."""
    guard = GuardPlan(control='j', hold_ms=300, earliest_ms=160, latest_ms=60)
    win = ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    seg1 = NS(loss=None, ms=100, segment=1)
    seg2 = NS(loss=None, ms=950, segment=2)
    drop = NS(loss=Loss(1300, 1300, 1330, .8, .65), ms=1330, segment=2)
    trial = _trial_event(frame=1080, sample_ms=1080, predicted_ms=1300, control='j', policy=2)

    # Other key 'd' held across gap and still held past 40ms grace -> confounded.
    ep_held = NS(
        frames=[seg1, seg2, drop],
        edges=[Edge(600, 1, 'd', True, 0, 0, None, False, 'keys'), Edge(1191, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard')],
        ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False,
    )
    ev_held = capture_intervention(ep_held, drop, guard)
    assert ev_held.press_lead_ms == 109 and ev_held.overlap and ev_held.parent_key is None
    assert _timing(ev_held).finding == 'shared_or_confounded' and not _superseded(ev_held, parent_window=win)

    # Other key 'd' held across gap but preempted within 40ms grace (1231 <= 1191+40, < drop) -> clean.
    ep_grace = NS(
        frames=[seg1, seg2, drop],
        edges=[
            Edge(600, 1, 'd', True, 0, 0, None, False, 'keys'),
            Edge(1191, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1231, 1, 'd', False, 0, 0, None, False, 'keys'),
        ],
        ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False,
    )
    ev_grace = capture_intervention(ep_grace, drop, guard)
    assert ev_grace.press_lead_ms == 109 and not ev_grace.overlap and ev_grace.parent_key == PARENT_KEY
    assert _superseded(ev_grace, parent_window=win)

    # Other key 'd' held across gap AND covering drop (600..1310) before late ordinary 'j' at 1320 -> confounded.
    ep_late = NS(
        frames=[seg1, seg2, drop],
        edges=[
            Edge(600, 1, 'd', True, 0, 0, None, False, 'keys'),
            Edge(1310, 1, 'd', False, 0, 0, None, False, 'keys'),
            Edge(1320, 2, 'j', True, 0, 0, None, False, 'keys'),
        ],
        ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False,
    )
    ev_late = capture_intervention(ep_late, drop, guard)
    assert ev_late.press_lead_ms == -20 and ev_late.overlap and _timing(ev_late).finding == 'shared_or_confounded'

    # Companion 'q' held across gap covering drop (600..1310) before late chord 'q+j' at 1320 -> confounded.
    chord_guard = GuardPlan(control='j', companion='q', hold_ms=300, earliest_ms=160, latest_ms=60)
    chord_win = ResponseWindow(control='j', companion='q', hold_ms=300, earliest_ms=160, latest_ms=60)
    chord_trial = _trial_event(frame=1080, sample_ms=1080, predicted_ms=1300, control='j', companion='q', policy=2)
    ep_comp = NS(
        frames=[seg1, seg2, drop],
        edges=[
            Edge(600, 1, 'q', True, 0, 0, None, False, 'keys'),
            Edge(1310, 1, 'q', False, 0, 0, None, False, 'keys'),
            Edge(1320, 2, 'q', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1320, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[10.0], player_trace=None, short=NS(history=[chord_trial]), inputs_truncated=False,
    )
    ev_comp = capture_intervention(ep_comp, drop, chord_guard)
    assert ev_comp.press_lead_ms == -20 and ev_comp.overlap and ev_comp.parent_key is None
    assert _timing(ev_comp).finding == 'shared_or_confounded' and not _superseded(ev_comp, parent_window=chord_win)


def test_missing_edge_history_truncation_and_player_handoff():
    """Truncated history, orphan release after drop, and player handoff preserve conservative confounding."""
    guard = GuardPlan(control='j', hold_ms=300, earliest_ms=160, latest_ms=60)
    win = ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    seg1 = NS(loss=None, ms=100, segment=1)
    seg2 = NS(loss=None, ms=950, segment=2)
    drop = NS(loss=Loss(1300, 1300, 1330, .8, .65), ms=1330, segment=2)
    trial = _trial_event(frame=1080, sample_ms=1080, predicted_ms=1300, control='j', policy=2)

    # 1. inputs_truncated=True blocks clean no_press and blocks parent supersession on a new trial.
    ep_tr_np = NS(frames=[seg1, seg2, drop], edges=[], ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=True)
    ev_tr_np = capture_intervention(ep_tr_np, drop, guard)
    assert ev_tr_np.press_lead_ms is None and ev_tr_np.overlap and _timing(ev_tr_np).finding == 'shared_or_confounded'

    ep_tr_ok = NS(
        frames=[seg1, seg2, drop],
        edges=[Edge(1191, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard')],
        ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=True,
    )
    ev_tr_ok = capture_intervention(ep_tr_ok, drop, guard)
    assert ev_tr_ok.press_lead_ms == 109 and ev_tr_ok.overlap and ev_tr_ok.parent_key is None
    assert not _superseded(ev_tr_ok, parent_window=win)

    # 2. Orphan release (missing down) of target key at/after drop -> overlap=True without fabricating press_lead_ms.
    ep_orp_t = NS(
        frames=[seg1, seg2, drop],
        edges=[Edge(1310, 1, 'j', False, 0, 0, None, False, 'keys')],
        ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False,
    )
    ev_orp_t = capture_intervention(ep_orp_t, drop, guard)
    assert ev_orp_t.press_lead_ms is None and ev_orp_t.overlap and _timing(ev_orp_t).finding == 'shared_or_confounded'

    # 3. Orphan release of another key > 40ms after trial onset -> overlap=True, blocks supersession.
    ep_orp_o = NS(
        frames=[seg1, seg2, drop],
        edges=[
            Edge(1191, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1260, 1, 'd', False, 0, 0, None, False, 'keys'),
        ],
        ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False,
    )
    ev_orp_o = capture_intervention(ep_orp_o, drop, guard)
    assert ev_orp_o.press_lead_ms == 109 and ev_orp_o.overlap and ev_orp_o.parent_key is None
    assert not _superseded(ev_orp_o, parent_window=win)

    # 4. Pre-segment hold transferred to player AFTER drop -> keeps press_lead_ms, overlap=True, release_lead_ms=None.
    ep_hand_post = NS(
        frames=[seg1, seg2, drop],
        edges=[
            Edge(600, 1, 'j', True, 0, 0, None, False, 'keys'),
            Edge(1315, 1, 'j', False, 0, 0, None, True, 'transferred'),
        ],
        ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False,
    )
    ev_hand_post = capture_intervention(ep_hand_post, drop, guard)
    assert ev_hand_post.press_lead_ms == 700 and ev_hand_post.release_lead_ms is None and ev_hand_post.overlap
    assert _timing(ev_hand_post).finding == 'shared_or_confounded'

    # 5. Pre-segment hold transferred to player BEFORE drop inside new segment -> no fabricated press, overlap=True.
    ep_hand_mid = NS(
        frames=[seg1, seg2, drop],
        edges=[
            Edge(600, 1, 'j', True, 0, 0, None, False, 'keys'),
            Edge(1100, 1, 'j', False, 0, 0, None, True, 'transferred'),
        ],
        ages=[10.0], player_trace=None, short=NS(history=[]), inputs_truncated=False,
    )
    ev_hand_mid = capture_intervention(ep_hand_mid, drop, guard)
    assert ev_hand_mid.press_lead_ms is None and ev_hand_mid.overlap
    assert _timing(ev_hand_mid).finding == 'shared_or_confounded'

    # 6. Pre-segment hold transferred BEFORE seg_start does not masquerade as an active agent hold in segment 2.
    ep_hand_pre = NS(
        frames=[seg1, seg2, drop],
        edges=[
            Edge(600, 1, 'j', True, 0, 0, None, False, 'keys'),
            Edge(800, 1, 'j', False, 0, 0, None, True, 'transferred'),
            Edge(1191, 2, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[10.0], player_trace=None, short=NS(history=[trial]), inputs_truncated=False,
    )
    ev_hand_pre = capture_intervention(ep_hand_pre, drop, guard)
    assert ev_hand_pre.press_lead_ms == 109 and not ev_hand_pre.overlap and ev_hand_pre.parent_key == PARENT_KEY
    assert _superseded(ev_hand_pre, parent_window=win)
