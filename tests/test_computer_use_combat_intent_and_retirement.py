"""Tests for unified explicit combat intent, admission/publish consistency, and combat retirement."""
from __future__ import annotations

from types import SimpleNamespace as NS

from src.computer_use.fast_actor.advice_contracts import AdviceReceipt
from src.computer_use.fast_actor.learning.attempt import Attempt, Review
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.tactics import Proposal
from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.combat_observation import explicit_combat_intent
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.directions import STANDARD, Directions
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.policy import Box, Signal
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.visual_events import VisualEvents
from tests.test_computer_use_combat_observation import push_drive
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_move_clock import setup_guard


def _make_attempt(directions: Directions, controls: list[str], default_guard: GuardPlan) -> Attempt:
    attempt = Attempt.__new__(Attempt)
    attempt.published_cues = {}
    attempt.directions = directions
    attempt.last_view_ms = 1000
    attempt.selections = []
    attempt.pending_counters = {}
    attempt.controls = tuple(controls)
    attempt.strategy = NS(default_guard=default_guard, detectors=NS(motor=NS(install_counter=lambda *a: None)))
    attempt.episode = Episode((320, 160), None, (), frozenset(), controls)
    attempt.episode.short.standby_guard = default_guard
    attempt.current = Review(frame=100, captured=1.0, receipt=AdviceReceipt(1, None, None), player_assisted=False)
    attempt.effects = []
    attempt.course = None
    attempt.navigator = None
    return attempt


def test_explicit_combat_intent_boundaries_without_key_name_inference():
    """Attached chunks (directional or non-directional, travel=True/False) never imply combat authorization."""
    pure_d = Drive(view='pan', keys=[], travel=False, chunk=dict(steps=[dict(control='d', duration_ms=450)]))
    dec_d = Decision(kind='drive', summary='offline', drive=pure_d)
    assert explicit_combat_intent(pure_d, decision=dec_d) is False
    assert explicit_combat_intent(pure_d) is False

    # Non-directional attached chunks on traversal (like R166 P6 shift sprint) or cold non-travel never infer combat.
    for travel in (True, False):
        for ctrl in ('shift', 'space', 'e', 'f', 'mouse_right', 'mouse_left'):
            attached = Drive(
                view='pan', keys=['w'] if travel else [], travel=travel,
                chunk=ActionChunk(steps=[ChunkAction(control=ctrl, duration_ms=120)]),
            )
            dec = Decision(kind='drive', summary='attached action', drive=attached)
            assert explicit_combat_intent(attached, decision=dec) is False
            assert explicit_combat_intent(attached) is False

    # Traversal, idle, and one-shot observe_motion probes remain False.
    assert not explicit_combat_intent(Drive(view='pan', keys=['w'], travel=True))
    assert not explicit_combat_intent(Drive(view='pan', keys=[]))
    probe = Drive(
        view='pan', keys=[], travel=False, observe_motion=True,
        chunk=ActionChunk(steps=[ChunkAction(control='shift', duration_ms=100)], repeat=False),
    )
    assert not explicit_combat_intent(probe, decision=Decision(kind='drive', summary='probe', drive=probe))

    # Real measurement, explicit button, explicit guard (even with travel=True like R166 P18), and combat hooks remain True.
    assert explicit_combat_intent(pure_d, decision=dec_d, measuring=True) is True
    assert explicit_combat_intent(Drive(view='pan', keys=[], button='mouse_left')) is True
    p18_drive = Drive(view='pan', keys=['s'], keys_ms=420, travel=True)
    p18_dec = Decision(
        kind='drive', summary='retreat with explicit guard',
        drive=p18_drive,
        guard=GuardPlan(control='mouse_right', hold_ms=260, earliest_ms=220, latest_ms=60),
    )
    assert explicit_combat_intent(p18_drive, decision=p18_dec) is True
    assert explicit_combat_intent(
        p18_drive, decision=Decision(kind='drive', summary='renew intercept', drive=p18_drive, reuse_intercept=True)
    ) is True


def test_admission_publish_and_invalidation_consistent_for_directional_chunks_and_combat_continuation():
    """Verify real Attempt.commit, VisualEvents.expired, pending_source, and retire_combat_policy stay aligned."""
    ijkl = Directions(forward='i', backward='k', left='j', right='l')
    controls = ['i', 'k', 'j', 'l', 'mouse_right', 'mouse_left']
    default_guard = GuardPlan(control='mouse_right', hold_ms=180, earliest_ms=220, latest_ms=60)
    attempt = _make_attempt(ijkl, controls, default_guard)

    pure_l = Drive(view='pan', keys=[], travel=False, chunk=dict(steps=[dict(control='l', duration_ms=450)]))
    dec_l = Decision(kind='drive', summary='offline directional', drive=pure_l)

    # 1. Outside combat: pure directional short chunk (remapped, travel=False) is non-combat at every stage.
    visual = VisualEvents()
    visual.publish('observation_lost', NS(seq=120), 1, effect='combat_observation_lost', urgent=True, refresh_review=True)
    assert visual.expired(
        100, measuring=False, tracking=False,
        combat=explicit_combat_intent(pure_l, decision=dec_l, measuring=False),
    ) is None

    attempt.commit(dec_l, 1, None, measuring=False, drive=pure_l)
    assert attempt.episode.short.combat_active is False
    assert attempt.episode.short.guard is None

    writer, _, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=controls)
    writer.directions = ijkl
    writer.short = attempt.episode.short
    writer.short.record = lambda *a, **kw: None
    writer.pending = (1, pure_l)
    writer.pending_source = (100, False)
    push_drive(writer, 1.00, generation=1, seq=105)
    assert writer.down == {'l'}

    # Stale observation_lost must NOT retire a non-combat pure-directional policy.
    sig_loss = Signal(
        revision=1, seq=120, captured=1.20, arrived=1.20, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None),
        controls=(),
    )
    writer.retire_combat_policy(sig_loss)
    push_drive(writer, 1.22, generation=1, seq=121)
    assert writer.drive == pure_l
    assert writer.down == {'l'}

    # 2. Inside active combat: pure directional chunk with defer_guard=False continues existing combat context
    #    (short.combat_active=True, guard carried) and IS retired consistently when pending on observation_lost.
    combat_dec = Decision(
        kind='drive', summary='engage with guard',
        drive=Drive(view='pan', keys=[], button='mouse_left'),
        guard=default_guard,
    )
    attempt.commit(combat_dec, 2, None, measuring=False, drive=combat_dec.drive)
    assert attempt.episode.short.combat_active is True
    assert attempt.episode.short.guard is not None

    attempt.commit(dec_l, 3, None, measuring=False, drive=pure_l)
    assert attempt.episode.short.combat_active is True
    assert attempt.episode.short.guard is not None
    writer.pending = (3, pure_l)
    writer.pending_source = (125, attempt.episode.short.combat_active)
    sig_loss2 = Signal(
        revision=1, seq=150, captured=1.50, arrived=1.50, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=2, offset=None),
        controls=(),
    )
    retired = writer.retire_combat_policy(sig_loss2)
    for g in retired:
        attempt.episode.short.retire_combat_observation(g)
    assert writer.pending == (3, Drive(view='pan', keys=[]))
    assert attempt.episode.short.combat_active is False
    assert attempt.episode.short.guard is None

    # 3. Inside active combat: pure directional chunk with defer_guard=True opts out of combat continuation.
    attempt.commit(combat_dec, 4, None, measuring=False, drive=combat_dec.drive)
    assert attempt.episode.short.combat_active is True
    dec_l_defer = Decision(kind='drive', summary='disengage sidestep', drive=pure_l, defer_guard=True)
    attempt.commit(dec_l_defer, 5, None, measuring=False, drive=pure_l)
    assert attempt.episode.short.combat_active is False
    assert attempt.episode.short.guard is None


def test_stale_pending_and_active_combat_policy_retired_without_touching_player_or_fresh_policy():
    """Audits active combat chunks, already-queued stale pending policies, player co-play, and fresh recovery."""
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64),
                      controls=['w', 'a', 's', 'd', 'mouse_left', 'mouse_right'])
    short, epoch, _, forecast, move = setup_guard()
    short.controls = frozenset(writer.scope.controls)
    short.record = lambda *a, **kw: None
    writer.short = short

    player_held: set[str] = set()
    player = NS(shared_state=lambda: (1, set(player_held)))
    writer.partner = CooperativePlay(NS(player=player), writer.scope.controls)
    relinquished = []
    writer.device.relinquish_reflex = lambda key: relinquished.append(key)
    writer.inputs.relinquish = lambda held: None

    combat_p102 = Drive(
        view='pan', keys=[],
        chunk=ActionChunk(steps=[
            ChunkAction(control='mouse_right', duration_ms=1000),
            ChunkAction(control='d', duration_ms=1000),
        ]),
    )
    short.publish(102, None, guard=GuardPlan(control='mouse_right', hold_ms=260, earliest_ms=220, latest_ms=40))
    short.offer_contact(forecast, move, 102, 1.0, epoch)
    assert short.appointment is not None

    writer.pending = (102, combat_p102)
    writer.pending_source = (15649, True)
    push_drive(writer, 1.00, generation=102, seq=15660)
    assert {'mouse_right', 'd'}.issubset(writer.down)
    player_held.add('d')

    stale_p103 = Drive(
        view='pan', keys=[],
        chunk=ActionChunk(steps=[
            ChunkAction(control='s', duration_ms=150),
            ChunkAction(control='mouse_left', at_ms=100, duration_ms=100),
        ]),
    )
    short.publish(103, None, guard=None, combat_active=True)
    writer.pending = (103, stale_p103)
    writer.pending_source = (15756, True)

    sig_loss = Signal(
        revision=1, seq=15789, captured=1.50, arrived=1.50, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=102, offset=None),
        controls=(),
    )
    in_flight_review = writer.visual.review
    retired_gens = writer.retire_combat_policy(sig_loss)
    for g in (102, *retired_gens):
        short.retire_combat_observation(g)

    assert in_flight_review.is_set()
    assert writer.visual.superseded_by == 'observation_lost'
    assert writer.visual.last_observation_loss == 15789
    assert writer.visual.urgent is True
    assert writer.visual.expired(15756, measuring=False, tracking=False, combat=True) == 'observation_lost'
    assert writer.visual.expired(15756, measuring=False, tracking=False, combat=False) is None
    assert writer.visual.expired(15791, measuring=False, tracking=False, combat=True) is None
    assert not writer.control_epoch.is_set()
    assert short.appointment is None and short.guard is None and not short.combat_active

    edges_before = len(edges)
    push_drive(writer, 1.52, generation=103, seq=15790)
    new_edges = edges[edges_before:]
    assert ('mouse_right', False) in new_edges
    assert ('d', False) not in new_edges
    assert 'd' in relinquished
    assert ('s', True) not in new_edges
    assert ('mouse_left', True) not in new_edges
    assert writer.generation == 103
    assert writer.down == set()

    fresh_p104 = Drive(view='pan', keys=['w'], travel=True)
    writer.pending = (104, fresh_p104)
    writer.pending_source = (15791, False)
    push_drive(writer, 1.60, generation=104, seq=15800)
    assert writer.generation == 104
    assert writer.down == {'w'}


def test_tactical_actor_retires_pre_loss_proposal_via_observation_loss_watermark():
    """Pre-loss TacticalActor proposal (like R160 f15768) is expired once observation_lost fires at f15789."""
    from tests.test_computer_use_tactical_actor import Model, session

    actor, episode, sample, epoch = session(Model(), NS(fast_note=None))
    short = episode.short
    short.publish(102, None, allow_experiment=True, combat_active=True)
    plan = GuardPlan(control='f', hold_ms=150, earliest_ms=200, latest_ms=80)
    event = dict(frame=15768, policy=102, status='ready')
    actor.proposal = Proposal(epoch=epoch, started=0.0, policy=102, plan=plan, event=event, watch=None)

    visual = VisualEvents()
    visual.publish('observation_lost', NS(seq=15789), 102, effect='combat_observation_lost',
                   urgent=True, refresh_review=True)
    after = max(visual.last_gauge_loss, visual.last_observation_loss)
    actor.apply(short, epoch, 102, 15790, after=after)

    assert actor.proposal is None
    assert event['status'] == 'expired_encounter'
    assert short.guard is None


def test_r166_p6_attached_chunk_executes_without_guard_preemption_and_preserves_p18_and_p17():
    """Fixed timing fixtures with real TimingProposal+Forecast(move=None,impact_key,subject) and named Move."""
    controls = ['w', 'a', 's', 'd', 'shift', 'space', 'e', 'mouse_left', 'mouse_right']
    standby = GuardPlan(control='mouse_right', hold_ms=280, earliest_ms=220, latest_ms=60, interrupt=True)
    attempt = _make_attempt(STANDARD, controls, standby)
    short = attempt.episode.short
    _, epoch, _, _, move = setup_guard()
    short.controls = frozenset(controls)
    short.record = lambda *a, **kw: None
    impact_prop = TimingProposal(
        evidence=ImpactEvidence(
            key='2' * 32,
            response=ResponseWindow(control='mouse_right', companion=None, hold_ms=280, earliest_ms=220, latest_ms=60),
            before=0.9625, after=0.85, reaction_ms=120,
        ),
        finding='no_press', anchor_frame=100, observed_horizon_ms=300,
        target_lead_ms=125, after_anchor_ms=175, next_test='first_trial',
    )

    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=controls)
    writer.short = short

    # 1) R166 P6 (f645): travel=True + keys=['w'] + attached non-directional chunk (shift), no combat/guard declaration.
    #    Movement/attached keys execute normally, standby_guard stays preloaded, unverified TimingProposals are declined.
    p6_drive = Drive(
        view='pan', keys=['w'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='shift', duration_ms=400)]),
    )
    attempt.commit(Decision(kind='drive', summary='traverse stairs with sprint chunk', drive=p6_drive), 6, None,
                   measuring=False, drive=p6_drive)
    assert short.standby_guard is standby
    assert short.guard is None and short.combat_active is False and short.allow_experiment is False
    assert short.allow_prompt is False
    writer.pending = (6, p6_drive)
    writer.pending_source = (645, short.combat_active)
    push_drive(writer, 1.00, generation=6, seq=710)
    assert {'w', 'shift'}.issubset(writer.down) and writer.policy_combat is False
    for fr, ms, contact_ms, subj in ((718, 12498, 12914, 89), (767, 13348, 13605, 113), (799, 13948, 14206, 112)):
        fc = Forecast(None, fr, ms, contact_ms, 0.30, 1.0, False,
                      source='impact', subject=subj, impact_key=impact_prop.evidence.key)
        short.offer_contact(fc, impact_prop, 6, 1.05, epoch)
        assert short.opportunities[-1]['status'] == 'declined' and short.appointment is None
        assert short.opportunities[-1]['impact_key'] == impact_prop.evidence.key
    assert ('mouse_right', True) not in edges

    # 2) R166 P17 (f2029 -> f2239 named move declined -> f2251 confirmed damage wakes standby_guard -> f2269 impact scheduled).
    p16 = Decision(kind='drive', summary='climb stairs', defer_guard=True, drive=Drive(view='pan', keys=['w'], travel=True))
    attempt.commit(p16, 16, None, measuring=False, drive=p16.drive)
    p17_drive = Drive(view='pan', keys=['w'], keys_ms=1800, travel=False)
    attempt.commit(Decision(kind='drive', summary='step forward', drive=p17_drive), 17, None, measuring=False, drive=p17_drive)
    assert short.guard is None and short.combat_active is False
    short.offer_contact(Forecast(move.number, 2239, 39147, 39531, 0.31, 1.0, False), move, 17, 2.0, epoch)
    assert short.opportunities[-1]['status'] == 'declined' and short.appointment is None

    engine = NS(condition=NS(notify_all=lambda: None))
    writer.pending = (17, p17_drive)
    writer.pending_source = (2029, False)
    push_drive(writer, 2.05, generation=17, seq=2141)
    sig_hit = Signal(
        revision=1, seq=2252, captured=2.30, arrived=2.30, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=17, offset=None),
        controls=(),
    )
    in_flight = writer.visual.review
    attempt.episode._on_confirmed_loss(Loss(2251, 39347, 39380, 0.9625, 0.85), sig_hit, 17, writer, engine)
    assert in_flight.is_set() and writer.visual.superseded_by == 'damage'
    assert short.guard is standby and short.combat_active is True
    fc_2269 = Forecast(None, 2269, 39697, 39956, 0.26, 1.0, False,
                       source='impact', subject=354, impact_key=impact_prop.evidence.key)
    short.offer_contact(fc_2269, impact_prop, 17, 2.35, epoch)
    assert short.opportunities[-1]['status'] == 'scheduled' and short.appointment is not None

    # 3) R166 P18 (f2253): travel=True WITH explicit guard schedules real TimingProposal and retires cleanly on loss.
    p18_guard = GuardPlan(control='mouse_right', hold_ms=260, earliest_ms=220, latest_ms=60, interrupt=False)
    p18_drive = Drive(view='pan', keys=['s'], keys_ms=420, travel=True)
    p18_dec = Decision(kind='drive', summary='retreat with explicit guard', drive=p18_drive, guard=p18_guard)
    attempt.commit(p18_dec, 18, None, measuring=False, drive=p18_drive)
    assert short.guard == p18_guard and short.guard_explicit is True and short.combat_active is True
    assert short.allow_prompt is True
    writer.pending = (18, p18_drive)
    writer.pending_source = (2253, True)
    push_drive(writer, 2.50, generation=18, seq=2340)
    assert writer.policy_combat is True and 's' in writer.down
    fc_2382 = Forecast(None, 2382, 41614, 41856, 0.30, 1.0, False,
                       source='impact', subject=354, impact_key=impact_prop.evidence.key)
    short.offer_contact(fc_2382, impact_prop, 18, 2.55, epoch)
    assert short.opportunities[-1]['status'] == 'scheduled'
    sig_loss = Signal(
        revision=1, seq=2400, captured=2.60, arrived=2.60, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=18, offset=None),
        controls=(),
    )
    retired = writer.retire_combat_policy(sig_loss)
    for g in retired:
        short.retire_combat_observation(g)
    assert writer.drive == Drive(view='pan', keys=[]) and writer.policy_combat is False
    assert short.guard is None and short.combat_active is False and short.appointment is None
