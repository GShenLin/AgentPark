"""Unit, negative, race, and boundedness tests for ShortHorizon + GuardJournal lifecycle receipts."""
from __future__ import annotations

from threading import Event, Thread
from types import SimpleNamespace as NS

import pytest

from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.guard_journal import (
    MAX_ACTIVE_APPOINTMENTS,
    MAX_LIVE_DISPATCHED,
    MAX_RECENT_JOURNAL,
    MAX_RETAINED_RETIREMENTS,
)
from src.computer_use.realtime.key_prompt import KeyHit, Watch
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_pattern import Rectangle


class _FixedMove:
    def __init__(self, number: int, lead_ms: int):
        self.number = number
        self.counter = None
        self._fixed_lead = lead_ms

    def experiment(self, plan, *, available_ms=2000, pending=()):
        return self._fixed_lead


def _guard(control: str = 'mouse_right', *, companion: str | None = None, hold_ms: int = 240,
           earliest_ms: int = 300, latest_ms: int = 40, interrupt: bool = False,
           fallback: GuardFallback | None = None) -> GuardPlan:
    return GuardPlan(control=control, companion=companion, hold_ms=hold_ms,
                     earliest_ms=earliest_ms, latest_ms=latest_ms, interrupt=interrupt, fallback=fallback)


def _signal(seq: int, generation: int, captured: float):
    return NS(seq=seq, captured=captured, match=NS(generation=generation, resources=()))


def _setup(controls=('mouse_right', 'shift', 'd', 'f', 'ctrl')):
    return ShortHorizon(frozenset(), controls, lambda *a, **kw: None), Event(), ChunkRunner()


def test_replacement_earlier_due_and_epoch_change_link_without_creating_trials():
    short, epoch, _ = _setup()
    short.publish(57, None, guard=_guard('shift', companion='d', earliest_ms=260, latest_ms=40))

    m1 = _FixedMove(1, 98)
    f1 = Forecast(1, 7101, 122343, 123091, 0.7, 1.0, True)
    short.offer_contact(f1, m1, 57, 122.343, epoch)
    first_id = short.appointment.appointment_id
    assert short.opportunities[-1]['status'] == 'scheduled'
    assert short.opportunities[-1]['lifecycle'] == 'scheduled'
    assert short.opportunities[-1]['due_ms'] == 122993

    # Later-due forecast in same epoch is rejected as earlier_pending without disturbing f1.
    m_late = _FixedMove(2, 60)
    f_late = Forecast(2, 7102, 122360, 123200, 0.7, 1.0, True)
    short.offer_contact(f_late, m_late, 57, 122.360, epoch)
    assert short.opportunities[-1]['status'] == 'earlier_pending'
    assert short.opportunities[-1]['blocked_by']['appointment_id'] == first_id
    assert short.opportunities[-1]['blocked_by']['frame'] == 7101
    assert short.appointment.appointment_id == first_id
    assert short.opportunities[0]['lifecycle'] == 'scheduled'
    assert list(short.guard_journal.retirements) == []

    # Earlier-due forecast replaces f1 cleanly with bidirectional links.
    m2 = _FixedMove(89, 125)
    f2 = Forecast(89, 7104, 122393, 122743, 0.8, 1.0, True)
    short.offer_contact(f2, m2, 57, 122.393, epoch)
    second_id = short.appointment.appointment_id
    assert second_id != first_id
    opp1, opp_late, opp2 = list(short.opportunities)
    assert opp1['status'] == 'scheduled' and opp1['lifecycle'] == 'replaced'
    assert opp1['cancel_reason'] == 'replaced_earlier_due'
    assert opp1['replaced_by']['appointment_id'] == second_id
    assert opp1['replaced_by']['frame'] == 7104
    assert opp1['replaced_by']['due_ms'] == 122618
    assert opp2['lifecycle'] == 'scheduled'
    assert opp2['replaces']['appointment_id'] == first_id
    assert opp2['replaces']['frame'] == 7101

    # Different epoch replaces f2 even with a later due time.
    epoch2 = Event()
    m3 = _FixedMove(90, 80)
    f3 = Forecast(90, 7105, 122410, 123500, 0.8, 1.0, True)
    short.offer_contact(f3, m3, 57, 122.410, epoch2)
    third_id = short.appointment.appointment_id
    assert opp2['lifecycle'] == 'replaced'
    assert opp2['cancel_reason'] == 'replaced_epoch_changed'
    assert opp2['replaced_by']['appointment_id'] == third_id
    assert short.opportunities[-1]['replaces']['appointment_id'] == second_id

    # Neither replacement ever became a trial.
    assert list(short.history) == []
    assert list(short.guard_journal.trials) == []
    retirements = short.guard_journal.retirement_snapshot()
    assert [(r['frame'], r['lifecycle'], r['cancel_reason']) for r in retirements] == [
        (7101, 'replaced', 'replaced_earlier_due'),
        (7104, 'replaced', 'replaced_epoch_changed'),
    ]


@pytest.mark.parametrize('scenario', [
    'policy_published_changed', 'policy_published_cleared', 'encounter_entered',
    'measured_choices_retired', 'combat_observation_lost', 'tactical_guard_cleared',
    'preempted_by_key_prompt',
])
def test_every_cancellation_path_records_exact_reason_without_trial(scenario):
    short, epoch, chunks = _setup()
    short.publish(10, None, guard=_guard('mouse_right', earliest_ms=300, latest_ms=40),
                  measuring=(scenario == 'measured_choices_retired'),
                  allow_prompt=(scenario == 'preempted_by_key_prompt'))
    move = _FixedMove(7, 120)
    fc = Forecast(7, 500, 10000, 10600, 0.8, 1.0, True)
    short.offer_contact(fc, move, 10, 10.0, epoch)
    appt_id = short.appointment.appointment_id

    if scenario == 'policy_published_changed':
        short.publish(11, None, guard=_guard('shift'), captured_ms=10200)
        expected_reason = 'policy_published'
        expected_by = {'policy': 11, 'captured_ms': 10200, 'next_guard_control': 'shift'}
    elif scenario == 'policy_published_cleared':
        short.publish(11, None, guard=None, captured_ms=10200, combat_active=False)
        expected_reason = 'policy_published'
        expected_by = {'policy': 11, 'captured_ms': 10200, 'next_guard_control': None}
    elif scenario == 'encounter_entered':
        short.entered(505, measuring=True)
        expected_reason = 'encounter_entered'
        expected_by = {'policy': 10, 'frame': 505, 'measuring': True}
    elif scenario == 'measured_choices_retired':
        short.retire_measured_choices(10)
        expected_reason = 'measured_choices_retired'
        expected_by = {'policy': 10}
    elif scenario == 'combat_observation_lost':
        short.retire_combat_observation(10)
        expected_reason = 'combat_observation_lost'
        expected_by = {'policy': 10}
    elif scenario == 'tactical_guard_cleared':
        short.apply_tactical_guard(None, frame=508)
        expected_reason = 'tactical_guard_cleared'
        expected_by = {'policy': 10, 'frame': 508}
    else:
        watch = Watch('f', Rectangle(left=100, top=100, right=180, bottom=180), 120, 490)
        hit = KeyHit(watch, (140, 140), 0.92, 0.25, 10100)
        sample = NS(frame=506, ms=10100, policy=10)
        short.offer_prompt(hit, sample, 10.1, epoch)
        short.select(_signal(506, 10, 10.1), epoch, chunks, 10.11, 0.1)
        expected_reason = 'preempted_by_key_prompt'
        expected_by = {'policy': 10, 'frame': 506, 'control': 'f'}

    assert short.appointment is None
    opp = short.opportunities[0]
    assert opp['status'] == 'scheduled' and opp['lifecycle'] == 'cancelled'
    assert opp['cancel_reason'] == expected_reason and opp['cancelled_by'] == expected_by
    assert opp['appointment_id'] == appt_id
    # Never turns cancellation into a timed_guard trial.
    assert [t for t in short.history if t.get('reason') == 'timed_guard'] == []
    assert list(short.guard_journal.trials) == []
    receipts = short.guard_journal.retirement_snapshot()
    assert len(receipts) == 1 and receipts[0]['appointment_id'] == appt_id
    assert receipts[0]['lifecycle'] == 'cancelled' and receipts[0]['cancel_reason'] == expected_reason
    assert receipts[0]['cancelled_by'] == expected_by


def test_dispatch_distinguishes_executed_rejected_and_dispatched_unpressed():
    short, epoch, chunks = _setup()
    short.publish(1, None, guard=_guard('mouse_right', earliest_ms=300, latest_ms=40))

    # 1) Executed (pressed & finished)
    m1 = _FixedMove(1, 120)
    f1 = Forecast(1, 100, 1000, 1500, 0.9, 1.0, True)
    short.offer_contact(f1, m1, 1, 1.0, epoch)
    id1 = short.appointment.appointment_id
    due1 = short.appointment.due
    short.select(_signal(101, 1, due1), epoch, chunks, due1, 0.1)
    assert short.opportunities[0]['lifecycle'] == 'dispatched'
    assert short.opportunities[0]['pressed'] is False
    assert short.history[-1]['appointment_id'] == id1

    chunks.active_controls(due1)
    chunks.record_press('mouse_right', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    short.guard_journal.sync_dispatched()
    assert short.opportunities[0]['lifecycle'] == 'executed'
    assert short.opportunities[0]['pressed'] is True
    assert short.opportunities[0]['trial_state'] == 'active'

    chunks.active_controls(due1 + 0.30)
    short.guard_journal.sync_dispatched()
    assert short.opportunities[0]['lifecycle'] == 'executed'
    assert short.opportunities[0]['trial_state'] == 'finished'

    # 2) Gate-rejected (late)
    m2 = _FixedMove(2, 120)
    f2 = Forecast(2, 120, 2000, 2500, 0.9, 1.0, True)
    short.offer_contact(f2, m2, 1, 2.0, epoch)
    id2 = short.appointment.appointment_id
    late_now = short.appointment.end + 0.05
    short.select(_signal(121, 1, late_now), epoch, chunks, late_now, 0.1)
    assert short.opportunities[1]['lifecycle'] == 'dispatch_rejected'
    assert short.opportunities[1]['trial_state'] == 'late'
    assert short.opportunities[1]['pressed'] is False
    assert short.history[-1]['appointment_id'] == id2

    # 3) Gate-rejected (busy while another non-preemptable reflex is running)
    busy_event = dict(frame=125, policy=1, reason='cue', state='active', presses={})
    assert chunks.trigger_reflex(
        ActionChunk(steps=[ChunkAction(control='ctrl', duration_ms=500)]),
        'cue', 3.0, cooldown_ms=0, event=busy_event,
    )
    m3 = _FixedMove(3, 120)
    f3 = Forecast(3, 130, 3000, 3300, 0.9, 1.0, True)
    short.offer_contact(f3, m3, 1, 3.0, epoch)
    due3 = short.appointment.due
    short.select(_signal(131, 1, due3), epoch, chunks, due3, 0.1)
    assert short.opportunities[2]['lifecycle'] == 'dispatch_rejected'
    assert short.opportunities[2]['trial_state'] == 'busy'
    assert short.opportunities[2]['pressed'] is False
    chunks.take_over(125)

    # 4) Gate-rejected (learned_unavailable)
    short.resource_blocks = frozenset({'mouse_right'})
    m4 = _FixedMove(4, 120)
    f4 = Forecast(4, 140, 4000, 4500, 0.9, 1.0, True)
    short.offer_contact(f4, m4, 1, 4.0, epoch)
    due4 = short.appointment.due
    short.select(_signal(141, 1, due4), epoch, chunks, due4, 0.1)
    assert short.opportunities[3]['lifecycle'] == 'dispatch_rejected'
    assert short.opportunities[3]['trial_state'] == 'learned_unavailable'
    assert short.opportunities[3]['pressed'] is False
    short.resource_blocks = frozenset()

    # 5) Dispatched and started, then withdrawn before any press lands -> dispatched_unpressed
    m5 = _FixedMove(5, 120)
    f5 = Forecast(5, 150, 5000, 5500, 0.9, 1.0, True)
    short.offer_contact(f5, m5, 1, 5.0, epoch)
    due5 = short.appointment.due
    short.select(_signal(151, 1, due5), epoch, chunks, due5, 0.1)
    assert short.opportunities[4]['lifecycle'] == 'dispatched'
    chunks.take_over(150)
    short.guard_journal.sync_dispatched()
    assert short.opportunities[4]['lifecycle'] == 'dispatched_unpressed'
    assert short.opportunities[4]['pressed'] is False
    assert short.opportunities[4]['trial_state'] == 'withdrawn'

    # None of the dispatched trials appeared in retirements.
    assert short.guard_journal.retirement_snapshot() == ()
    summary = short.guard_journal.lifecycle_summary()
    assert summary['scheduled'] == 5
    assert summary['pressed'] == 1
    assert summary['lifecycles'] == {'executed': 1, 'dispatch_rejected': 3, 'dispatched_unpressed': 1}


def test_negative_guards_do_not_falsely_cancel_active_appointment():
    short, epoch, chunks = _setup()
    short.publish(1, None, guard=_guard('mouse_right'), allow_prompt=True, measuring=False)
    move = _FixedMove(1, 120)
    short.offer_contact(Forecast(1, 200, 2000, 2600, 0.8, 1.0, True), move, 1, 2.0, epoch)
    appt_id = short.appointment.appointment_id

    # Validation failures in publish leave appointment intact.
    with pytest.raises(Exception):
        short.publish(2, None, guard=_guard('z'))
    with pytest.raises(ValueError):
        short.publish(1, None, guard=_guard('mouse_right'))
    assert short.appointment is not None and short.appointment.appointment_id == appt_id

    # Non-matching entered frame, non-measured retire, non-None tactical guard, and stale prompt are no-ops.
    short.entered(200, measuring=False)
    short.retire_measured_choices(1)
    short.apply_tactical_guard(_guard('ctrl'), frame=201)
    watch = Watch('f', Rectangle(left=10, top=10, right=60, bottom=60), 100, 195)
    short.offer_prompt(KeyHit(watch, (20, 20), 0.9, 0.2, 2050), NS(frame=201, ms=2050, policy=1), 2.05, epoch)
    short.select(_signal(201, 1, 2.28), epoch, chunks, 2.30, 0.1)  # stale prompt (prompt age > max_age), fresh signal
    assert short.history[-1]['reason'] == 'key_prompt' and short.history[-1]['state'] == 'stale'

    assert short.appointment is not None and short.appointment.appointment_id == appt_id
    assert short.opportunities[0]['lifecycle'] == 'scheduled'
    assert short.guard_journal.retirement_snapshot() == ()


def test_races_do_not_cross_policies_duplicate_retire_or_overwrite_newer_entries():
    short, epoch, chunks = _setup()
    short.publish(59, None, guard=_guard('shift'), measuring=True)
    m = _FixedMove(1, 120)
    short.offer_contact(Forecast(1, 7335, 126411, 127193, 0.8, 1.0, True), m, 59, 126.411, epoch)
    id_p59 = short.appointment.appointment_id

    # Publish P60 cancels P59 appointment.
    short.publish(60, None, guard=_guard('mouse_right'), measuring=True, captured_ms=126700)
    assert short.opportunities[0]['lifecycle'] == 'cancelled'
    assert short.opportunities[0]['cancel_reason'] == 'policy_published'

    # Schedule two same-frame offers in P60 where second has earlier due.
    m_slow = _FixedMove(2, 80)
    m_fast = _FixedMove(3, 140)
    short.offer_contact(Forecast(2, 7400, 127500, 128300, 0.8, 1.0, True), m_slow, 60, 127.5, epoch)
    id_p60_a = short.appointment.appointment_id
    short.offer_contact(Forecast(3, 7400, 127500, 128100, 0.8, 1.0, True), m_fast, 60, 127.5, epoch)
    id_p60_b = short.appointment.appointment_id
    assert id_p60_a != id_p60_b

    # Late/stale calls from P59 must NOT affect P60's active appointment or P59's receipt.
    short.offer_contact(Forecast(1, 7340, 126500, 127000, 0.8, 1.0, True), m, 59, 126.5, epoch)
    assert short.opportunities[-1]['status'] == 'obsolete'
    short.retire_measured_choices(59)
    short.retire_combat_observation(59)
    assert short.appointment is not None and short.appointment.appointment_id == id_p60_b
    assert short.opportunities[0]['cancel_reason'] == 'policy_published'
    assert short.opportunities[1]['lifecycle'] == 'replaced'
    assert short.opportunities[1]['replaced_by']['appointment_id'] == id_p60_b
    assert short.opportunities[2]['lifecycle'] == 'scheduled'

    # Duplicate retire_combat_observation(60) emits only ONE receipt and preserves id_p60_a's replaced status.
    short.retire_combat_observation(60)
    short.retire_combat_observation(60)
    assert short.appointment is None
    assert short.opportunities[1]['lifecycle'] == 'replaced'
    assert short.opportunities[2]['lifecycle'] == 'cancelled'
    assert short.opportunities[2]['cancel_reason'] == 'combat_observation_lost'
    receipts = short.guard_journal.retirement_snapshot()
    assert [(r['appointment_id'], r['policy'], r['cancel_reason']) for r in receipts] == [
        (id_p59, 59, 'policy_published'),
        (id_p60_a, 60, 'replaced_earlier_due'),
        (id_p60_b, 60, 'combat_observation_lost'),
    ]

    # Manual external clear of short.appointment must not fabricate a false cancellation/replacement.
    short.publish(61, None, guard=_guard('mouse_right'))
    short.offer_contact(Forecast(2, 7500, 129000, 129600, 0.8, 1.0, True), m_slow, 61, 129.0, epoch)
    short.appointment = None
    short.offer_contact(Forecast(3, 7505, 129100, 129500, 0.8, 1.0, True), m_fast, 61, 129.1, epoch)
    assert 'replaces' not in short.opportunities[-1]
    assert len(short.guard_journal.retirement_snapshot()) == 3


def test_journal_bounds_trim_and_concurrent_access():
    short, epoch, chunks = _setup()
    short.publish(1, None, guard=_guard('mouse_right', earliest_ms=300, latest_ms=40))
    total = MAX_RETAINED_RETIREMENTS + 120
    move = _FixedMove(1, 100)
    for i in range(total):
        frame = 100 + i
        # Decreasing due time isn't needed if we cancel via publish or rotate epochs.
        ep = Event()
        short.offer_contact(Forecast(1, frame, frame * 20, frame * 20 + 400, 0.8, 1.0, True), move, 1, frame * 0.02, ep)
    short.retire_combat_observation(1)

    j = short.guard_journal
    assert len(j.recent) == MAX_RECENT_JOURNAL and len(j.recent_retirements) == MAX_RECENT_JOURNAL
    assert len(j.retirements) == MAX_RETAINED_RETIREMENTS
    assert len(j._active) <= MAX_ACTIVE_APPOINTMENTS and len(j._live_dispatched) <= MAX_LIVE_DISPATCHED

    cutoff = 100 + total - 25
    j.trim(cutoff)
    assert all(o['frame'] >= cutoff for o in j.opportunities)
    assert all(r['frame'] >= cutoff for r in j.retirements)
    assert len(j.recent_retirements) == MAX_RECENT_JOURNAL  # ring buffer stays intact independently of trim

    # Concurrent trim/snapshot/summary alongside schedule/cancel/dispatch produces no errors.
    short2, ep2, ch2 = _setup()
    short2.publish(1, None, guard=_guard('mouse_right', earliest_ms=300, latest_ms=40))
    errors: list[Exception] = []
    stop = Event()

    def reader():
        try:
            k = 0
            while not stop.is_set():
                short2.guard_journal.snapshot(short2.history, 0, 100000)
                short2.guard_journal.retirement_snapshot()
                short2.guard_journal.lifecycle_summary()
                short2.guard_journal.trim(max(0, k - 20))
                k += 1
        except Exception as exc:
            errors.append(exc)

    t = Thread(target=reader, daemon=True)
    t.start()
    try:
        for i in range(1, 150):
            short2.offer_contact(Forecast(1, i, i * 30, i * 30 + 350, 0.8, 1.0, True), move, 1, i * 0.03, Event())
            if i % 3 == 0:
                due = short2.appointment.due
                short2.select(_signal(i, 1, due), short2.appointment.epoch, ch2, due, 0.1)
                ch2.active_controls(due)
                ch2.record_press('mouse_right', origin=f'reflex:{ch2.reflex.reason}', reflex=ch2.reflex)
                ch2.active_controls(due + 0.3)
            elif i % 3 == 1:
                short2.entered(i + 1)
    finally:
        stop.set()
        t.join(timeout=2.0)
    assert errors == []
