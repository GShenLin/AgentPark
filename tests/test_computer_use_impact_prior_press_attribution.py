"""Regressions for released prior ordinary presses never masking real executed timed_guard trials."""
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.impact_evidence import capture_intervention
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan, MoveClock
from src.computer_use.realtime.move_playbook import CounterBeat, CounterFallback, MoveCounter
from src.computer_use.realtime.phase_match import Study
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion

PRIMARY_PLAN = GuardPlan(
    control='j', hold_ms=300, earliest_ms=160, latest_ms=60,
    fallback=GuardFallback(control='k', companion='q', hold_ms=180),
)
NEW_KEY_PLAN = GuardPlan(control='e', hold_ms=60, earliest_ms=350, latest_ms=250)


def _proposal(evidence: ImpactEvidence, anchor: int, horizon_ms: int = 420) -> TimingProposal:
    return TimingProposal.model_validate(
        propose_timing(evidence.model_dump(), [dict(anchor=anchor, lead_ms=horizon_ms)])
    )


def _eval_supersession(parent_key: str, parent: TimingProposal, timing: TimingProposal) -> bool:
    before = Study(frame=820, at_ms=820, timing=parent, tested=1, passes=1, candidates=[])
    after = Study(frame=1300, at_ms=1300, timing=timing, tested=1, passes=1, candidates=[])
    reader = MoveClock([])
    reader._subject_scores(1330, 1330, 1, (), [before])
    assert parent_key in reader.proposals
    reader._subject_scores(1330, 1330, 1, (), [before, after])
    return parent_key not in reader.proposals


def _run_scheduler_prior_press(
    *,
    early: str | None,
    swap: bool = True,
    fallback: bool = False,
    per_move: bool = False,
    early_hold_ms: int = 50,
    late_action: tuple[int, str] | None = None,
    unarmed: bool = False,
):
    """Run real DriveScheduler + ShortHorizon + Episode + Study + MoveClock with a simulated device."""
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    controls = ('q', 'e', 'f', 'j', 'k')
    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: physical.append((round(clock[0] * 1000), key, down)),
        relinquish_reflex=lambda key: None,
    )
    inputs = NS(dispatched=lambda *args: None, relinquish=lambda held: None, player=None)
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    ep = Episode((1280, 720), None, (), frozenset(), set(controls))
    sh = ep.short
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=sh)

    def tick(ms: int, generation: int = 1) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        sig = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    sh.publish(1, None, guard=PRIMARY_PLAN, captured_ms=990)
    writer.pending = 1, (Drive(view='pan', keys=[early], keys_ms=early_hold_ms) if early else Drive(view='pan', keys=[]))
    tick(1000, 1)
    tick(1060, 1)

    parent_key = 'b' * 32
    parent_win = ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    parent = _proposal(ImpactEvidence(key=parent_key, response=parent_win, before=0.9, after=0.8, reaction_ms=18), 400)
    if per_move:
        scheduled = MoveCounter(
            beats=[CounterBeat(control='j', companion='f', hold_ms=205)],
            earliest_ms=210, latest_ms=45, authorized=True,
            fallback=CounterFallback(control='k', companion='q', hold_ms=165),
        )
        move = NS(number=7, counter=scheduled, experiment=lambda plan, **kw: 110)
        prediction = Forecast(7, 1080, 1080, 1300, 0.91, 1.0, True)
    else:
        scheduled = PRIMARY_PLAN
        move = parent
        prediction = Forecast(None, 1080, 1080, 1300, 0.91, 1.0, False, source='impact', subject=1, impact_key=parent_key)

    sh.offer_contact(prediction, move, 1, 1.08, writer.control_epoch)
    assert sh.appointment and sh.appointment.lead == 110 and sh.appointment.due_ms == 1190
    if swap:
        sh.apply_tactical_guard(NEW_KEY_PLAN, frame=1100)
    if fallback:
        sh.state_reading = writer.control_epoch, 1.18, frozenset({'j'})
    tick(1191, 1)
    if swap:
        sh.publish(2, None, guard=(None if unarmed else NEW_KEY_PLAN), captured_ms=1200)
        writer.pending = 2, Drive(view='pan', keys=[])
    elif unarmed:
        sh.publish(2, None, guard=None, captured_ms=1200)
        writer.pending = 2, Drive(view='pan', keys=[])
    generation = 2 if (swap or unarmed) else 1
    if late_action is not None:
        late_ms, late_key = late_action
        for ms in (1250, 1280, 1300, 1330):
            tick(ms, generation)
        # Simulate a concurrent or confirmation-period non-guard key press (e.g. another subsystem/chunk/player edge).
        ordered = sorted((*ep.edges, Edge(late_ms, generation, late_key, True, 0, 0, None, False, 'chunk')), key=lambda e: e.ms)
        ep.edges.clear()
        ep.edges.extend(ordered)
        physical.append((late_ms, late_key, True))
        physical.sort(key=lambda item: item[0])
    else:
        for ms in (1280, 1300, 1330):
            tick(ms, generation)

    sample = Sample(1330, 1330, generation, b'', 0.65, Loss(1300, 1300, 1330, 0.8, 0.65), Motion(), 1)
    ep.frames.extend((Sample(900, 900, 1, b'', 0.8, None, Motion(), 1), sample))
    ep.ages.append(18)
    assert physical == [(e.ms, e.key, e.down) for e in ep.edges]
    if late_action is not None:
        assert (late_action[0], late_action[1], True) in physical
    ev = capture_intervention(ep, sample, sh.guard)
    timing = _proposal(ev, 1010)
    replaced = _eval_supersession(parent_key, parent, timing)
    return ev, timing, replaced


@pytest.mark.parametrize(
    'name, kwargs, expected_win, expect_replaced, expect_next_lead',
    [
        ('prior_unrelated', dict(early='f', swap=True, fallback=False),
         ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60), True, 134),
        ('prior_new_key', dict(early='e', swap=True, fallback=False),
         ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60), True, 134),
        ('prior_new_key_fallback', dict(early='e', swap=True, fallback=True),
         ResponseWindow(control='k', companion='q', hold_ms=180, earliest_ms=160, latest_ms=60), True, 134),
        ('fallback_prior_primary', dict(early='j', swap=False, fallback=True),
         ResponseWindow(control='k', companion='q', hold_ms=180, earliest_ms=160, latest_ms=60), True, 134),
        ('move_fallback_prior_primary', dict(early='j', swap=False, fallback=True, per_move=True),
         ResponseWindow(control='k', companion='q', hold_ms=165, earliest_ms=210, latest_ms=45), False, 77),
    ],
)
def test_released_prior_ordinary_press_never_masks_executed_guard_or_fallback(
    name, kwargs, expected_win, expect_replaced, expect_next_lead,
):
    ev, timing, replaced = _run_scheduler_prior_press(**kwargs)
    assert ev.response == expected_win, name
    assert ev.press_lead_ms == 109 and ev.release_lead_ms is None and not ev.overlap, name
    assert ev.predicted_frame == 1080 and ev.previous_request_ms == 110 and ev.predicted_error_ms == 0, name
    assert timing.finding == 'overlap_with_drop' and timing.target_lead_ms == expect_next_lead, name
    assert replaced is expect_replaced, name


def test_real_scheduler_conflict_and_unarmed_counterexamples():
    # Preempted-at-onset movement key (released by DriveScheduler at 1191) stays clean.
    ev_preempt, timing_preempt, rep_preempt = _run_scheduler_prior_press(early='e', swap=True, early_hold_ms=350)
    assert ev_preempt.response == ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    assert ev_preempt.press_lead_ms == 109 and not ev_preempt.overlap and rep_preempt
    assert timing_preempt.finding == 'overlap_with_drop'

    # Simultaneous occupancy via scheduler: 'e' pressed at 1250 while 'j' is held across 1191..1330 -> confounded.
    ev_simul, timing_simul, rep_simul = _run_scheduler_prior_press(
        early='e', swap=True, late_action=(1250, 'e'),
    )
    assert ev_simul.response == ResponseWindow(control='j', companion=None, hold_ms=300, earliest_ms=160, latest_ms=60)
    assert ev_simul.press_lead_ms == 109 and ev_simul.overlap and ev_simul.parent_key is None
    assert timing_simul.finding == 'shared_or_confounded' and not rep_simul

    # Confirmation-period later action: 'e' pressed at 1315 after drop (1300) cannot erase conflict.
    ev_later, timing_later, rep_later = _run_scheduler_prior_press(
        early='e', swap=True, fallback=True, late_action=(1315, 'e'),
    )
    assert ev_later.response == ResponseWindow(control='k', companion='q', hold_ms=180, earliest_ms=160, latest_ms=60)
    assert ev_later.press_lead_ms == 109 and ev_later.overlap and ev_later.parent_key is None
    assert timing_later.finding == 'shared_or_confounded' and not rep_later

    # Unarmed at confirmation (guard=None) never restores old authorization even after prior press.
    ev_unarmed, timing_unarmed, rep_unarmed = _run_scheduler_prior_press(early='e', swap=True, unarmed=True)
    assert ev_unarmed.response is None and ev_unarmed.press_lead_ms is None
    assert timing_unarmed.finding == 'no_response_plan' and not rep_unarmed


def _make_trial(control: str, *, companion=None, frame=1080, sample_ms=1080, predicted_ms=1300,
                hold_ms=180, earliest_ms=160, latest_ms=60, state='active', presses=None, yielded=None):
    trial = dict(
        frame=frame, policy=1, reason='timed_guard', state=state, move=None,
        control=control, companion=companion, hold_ms=hold_ms,
        earliest_ms=earliest_ms, latest_ms=latest_ms,
        sample_ms=sample_ms, predicted_ms=predicted_ms, lead_ms=110,
        impact_key='b' * 32,
        presses=presses if presses is not None else {k: 1 for k in (control, companion) if k},
    )
    if yielded is not None:
        trial['yielded'] = yielded
    return trial


def test_carried_hold_late_guard_yield_lag_missing_companion_and_invalid_history():
    seg = NS(loss=None, ms=700, segment=1)
    prior_drop = NS(loss=Loss(850, 850, 880, 0.9, 0.8), ms=880, segment=1)
    sample = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=1)
    fb_trial = _make_trial('k', companion='q')
    j_trial = _make_trial('j', hold_ms=300)

    # Simultaneous occupancy held past preemption grace ('e' 1000..1260 overlapping 'j' 1191..1330) -> confounded.
    ev_past_grace = capture_intervention(
        NS(
            frames=[seg, sample],
            edges=[
                Edge(1000, 1, 'e', True, 0, 0, None, False, 'chunk'),
                Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
                Edge(1260, 1, 'e', False, 0, 0, None, False, 'chunk'),
            ],
            ages=[18.0], player_trace=None, short=NS(history=[j_trial]),
        ),
        sample, NEW_KEY_PLAN,
    )
    assert ev_past_grace.response.control == 'j' and ev_past_grace.press_lead_ms == 109 and ev_past_grace.overlap
    assert ev_past_grace.parent_key is None and _proposal(ev_past_grace, 1010).finding == 'shared_or_confounded'

    # Carried-over hold on guard.control ('j' 810..1310) covering drop + late fallback 'q+k' at 1320 -> confounded.
    ep_carry_late = NS(
        frames=[seg, prior_drop, sample],
        edges=[
            Edge(810, 1, 'j', True, 0, 0, None, False, 'chunk'),
            Edge(1310, 1, 'j', False, 0, 0, None, False, 'chunk'),
            Edge(1320, 1, 'q', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1320, 1, 'k', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[fb_trial]),
    )
    ev_cl = capture_intervention(ep_carry_late, sample, PRIMARY_PLAN)
    assert ev_cl.overlap and ev_cl.parent_key is None and _proposal(ev_cl, 1010).finding == 'shared_or_confounded'

    # Non-carried guard.control ('j' 1000..1310) covering drop + late fallback 'q+k' at 1320 -> confounded.
    ep_cov_late = NS(
        frames=[seg, sample],
        edges=[
            Edge(1000, 1, 'j', True, 0, 0, None, False, 'chunk'),
            Edge(1310, 1, 'j', False, 0, 0, None, False, 'chunk'),
            Edge(1320, 1, 'q', True, 0, 0, 1080, False, 'reflex:timed_guard'),
            Edge(1320, 1, 'k', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[fb_trial]),
    )
    ev_cov = capture_intervention(ep_cov_late, sample, PRIMARY_PLAN)
    assert ev_cov.overlap and ev_cov.parent_key is None and _proposal(ev_cov, 1010).finding == 'shared_or_confounded'

    # Prior released ordinary 'e' (1000..1060) + clean late 'j' (1320) with caught-up timeline -> clean late.
    quiet = PlayerTimeline(['e', 'j'])
    quiet.sample(dict(available=True, events=[]), 1330)
    ep_late_ok = NS(
        frames=[seg, sample],
        edges=[
            Edge(1000, 1, 'e', True, 0, 0, None, False, 'chunk'),
            Edge(1060, 1, 'e', False, 0, 0, None, False, 'chunk'),
            Edge(1320, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=quiet, short=NS(history=[j_trial]),
    )
    ev_lok = capture_intervention(ep_late_ok, sample, NEW_KEY_PLAN)
    assert ev_lok.response.control == 'j' and ev_lok.press_lead_ms == -20 and not ev_lok.overlap
    assert ev_lok.parent_key == 'b' * 32 and _proposal(ev_lok, 1010).finding == 'late'

    # Yielded, lagging player timeline, missing companion, bad sample_ms, and consumed prediction all block parent.
    base_edges = [
        Edge(1000, 1, 'e', True, 0, 0, None, False, 'chunk'),
        Edge(1060, 1, 'e', False, 0, 0, None, False, 'chunk'),
        Edge(1191, 1, 'k', True, 0, 0, 1080, False, 'reflex:timed_guard'),
    ]
    ev_miss = capture_intervention(
        NS(frames=[seg, sample], edges=base_edges, ages=[18.0], player_trace=None, short=NS(history=[fb_trial])),
        sample, NEW_KEY_PLAN,
    )
    assert ev_miss.response.control == 'k' and ev_miss.missing_companion and ev_miss.parent_key is None
    assert _proposal(ev_miss, 1010).finding == 'incomplete_chord'

    full_edges = base_edges[:2] + [Edge(1191, 1, 'q', True, 0, 0, 1080, False, 'reflex:timed_guard'), base_edges[2]]
    lag = PlayerTimeline(['e', 'k', 'q'])
    lag.sample(dict(available=True, events=[]), 1320)
    ev_lag = capture_intervention(
        NS(frames=[seg, sample], edges=full_edges, ages=[18.0], player_trace=lag, short=NS(history=[fb_trial])),
        sample, NEW_KEY_PLAN,
    )
    assert ev_lag.overlap and ev_lag.parent_key is None and _proposal(ev_lag, 1010).finding == 'shared_or_confounded'

    ev_yield = capture_intervention(
        NS(frames=[seg, sample], edges=full_edges, ages=[18.0], player_trace=None,
           short=NS(history=[_make_trial('k', companion='q', yielded={'k': 'occupied'})])),
        sample, NEW_KEY_PLAN,
    )
    assert ev_yield.overlap and ev_yield.parent_key is None and _proposal(ev_yield, 1010).finding == 'shared_or_confounded'

    ev_bad_time = capture_intervention(
        NS(frames=[seg, sample], edges=full_edges, ages=[18.0], player_trace=None,
           short=NS(history=[_make_trial('k', companion='q', sample_ms=1200)])),
        sample, NEW_KEY_PLAN,
    )
    assert ev_bad_time.predicted_frame is None and ev_bad_time.parent_key is None

    # Consumed prior timed_guard (before prior drop confirmed at 880) cannot be reused on current drop.
    consumed_trial = _make_trial('j', frame=820, sample_ms=820, predicted_ms=860, hold_ms=300)
    ep_consumed = NS(
        frames=[seg, prior_drop, sample],
        edges=[
            Edge(830, 1, 'j', True, 0, 0, 820, False, 'reflex:timed_guard'),
            Edge(870, 1, 'j', False, 0, 0, None, False, 'reflex:timed_guard'),
            Edge(1000, 1, 'e', True, 0, 0, None, False, 'chunk'),
            Edge(1060, 1, 'e', False, 0, 0, None, False, 'chunk'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[consumed_trial]),
    )
    ev_cons = capture_intervention(ep_consumed, sample, NEW_KEY_PLAN)
    assert ev_cons.response.control == 'e' and ev_cons.predicted_frame is None and ev_cons.parent_key is None


def test_history_ordering_never_blindly_picks_newest_or_hides_competing_trials():
    seg = NS(loss=None, ms=900, segment=1)
    sample = NS(loss=Loss(1300, 1300, 1330, 0.8, 0.65), ms=1330, segment=1)
    valid_j = _make_trial('j', frame=1080, sample_ms=1080, predicted_ms=1300, hold_ms=300)
    future_e = _make_trial('e', frame=1310, sample_ms=1310, predicted_ms=1520, hold_ms=60, state='late', presses={})

    # Newer rejected/future history entry after valid_j must not shadow valid_j.
    ep_newer_rejected = NS(
        frames=[seg, sample],
        edges=[
            Edge(1000, 1, 'e', True, 0, 0, None, False, 'chunk'),
            Edge(1060, 1, 'e', False, 0, 0, None, False, 'chunk'),
            Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[valid_j, future_e]),
    )
    ev_nr = capture_intervention(ep_newer_rejected, sample, NEW_KEY_PLAN)
    assert ev_nr.response.control == 'j' and ev_nr.press_lead_ms == 109 and not ev_nr.overlap
    assert ev_nr.predicted_frame == 1080 and ev_nr.parent_key == 'b' * 32

    # Two competing aligned timed_guard trials active after sample_ms -> confounded, never supersedes parent.
    early_f = _make_trial('f', frame=1060, sample_ms=1060, predicted_ms=1260, hold_ms=120)
    ep_compete = NS(
        frames=[seg, sample],
        edges=[
            Edge(1100, 1, 'f', True, 0, 0, 1060, False, 'reflex:timed_guard'),
            Edge(1150, 1, 'f', False, 0, 0, None, False, 'reflex:timed_guard'),
            Edge(1191, 1, 'j', True, 0, 0, 1080, False, 'reflex:timed_guard'),
        ],
        ages=[18.0], player_trace=None, short=NS(history=[early_f, valid_j]),
    )
    ev_comp = capture_intervention(ep_compete, sample, NEW_KEY_PLAN)
    assert ev_comp.response.control == 'j' and ev_comp.press_lead_ms == 109 and ev_comp.overlap
    assert ev_comp.parent_key is None and _proposal(ev_comp, 1010).finding == 'shared_or_confounded'
