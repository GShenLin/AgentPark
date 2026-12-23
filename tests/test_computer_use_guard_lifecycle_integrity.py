"""Ownership, late-cancel, wrong/duplicate dispatch, and deep-copy snapshot isolation tests."""
from __future__ import annotations

from dataclasses import replace
import subprocess
import sys
from threading import Event
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample
from src.computer_use.realtime import guard_journal as gj_mod
from src.computer_use.realtime import horizon_contracts as hc_mod
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.trajectory import Motion


class _FixedMove:
    def __init__(self, number: int, lead_ms: int, counter=None):
        self.number = number
        self.counter = counter
        self._fixed_lead = lead_ms

    def experiment(self, plan, *, available_ms=2000, pending=()):
        return self._fixed_lead


def _signal(seq: int, generation: int, captured: float):
    return NS(seq=seq, captured=captured, match=NS(generation=generation, resources=()))


def test_wrong_policy_or_frame_cancel_never_consumes_active_appointment():
    short = ShortHorizon(frozenset(), ('j', 'e'), lambda *a, **kw: None)
    epoch = Event()
    short.publish(1, None, guard=GuardPlan(control='j', hold_ms=130, earliest_ms=260, latest_ms=60))
    f = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    short.offer_contact(f, _FixedMove(7, 120), 1, 1.01, epoch)
    original = short.appointment
    journal = short.guard_journal

    # Wrong policy or wrong frame with the same appointment_id must be rejected WITHOUT popping _active.
    assert journal.cancel(replace(original, generation=2), 'combat_observation_lost', policy=2) is None
    assert journal.cancel(replace(original, forecast=replace(f, frame=9999)), 'combat_observation_lost', policy=1) is None
    assert journal.retirement_snapshot() == ()
    assert journal.opportunity_snapshot()[0]['lifecycle'] == 'scheduled'

    # The real policy-1 retirement must still succeed and record the cancellation.
    short.retire_combat_observation(1)
    receipts = journal.retirement_snapshot()
    assert len(receipts) == 1
    assert receipts[0]['appointment_id'] == original.appointment_id
    assert receipts[0]['policy'] == 1 and receipts[0]['cancel_reason'] == 'combat_observation_lost'
    assert journal.opportunity_snapshot()[0]['lifecycle'] == 'cancelled'


def test_wrong_duplicate_or_cancelled_dispatch_never_becomes_real_trial():
    short = ShortHorizon(frozenset(), ('j',), lambda *a, **kw: None)
    epoch = Event()
    chunks = ChunkRunner()
    short.publish(1, None, guard=GuardPlan(control='j', hold_ms=130, earliest_ms=260, latest_ms=60))
    f = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    short.offer_contact(f, _FixedMove(7, 120), 1, 1.01, epoch)
    original = short.appointment
    journal = short.guard_journal

    # 1) Wrong policy / wrong frame direct record_dispatch does NOT pop active entry or append a trial.
    bogus_policy = dict(frame=1010, policy=2, reason='timed_guard', state='active', presses={})
    bogus_frame = dict(frame=9999, policy=1, reason='timed_guard', state='active', presses={})
    assert journal.record_dispatch(replace(original, generation=2), bogus_policy) is False
    assert journal.record_dispatch(replace(original, forecast=replace(f, frame=9999)), bogus_frame) is False
    assert list(journal.trials) == []
    assert journal.opportunity_snapshot()[0]['lifecycle'] == 'scheduled'

    # 2) Real dispatch succeeds once.
    due = original.due
    short.select(_signal(1015, 1, due), epoch, chunks, due, 0.1)
    assert len(journal.trials) == 1 and len(short.history) == 1
    assert journal.opportunity_snapshot()[0]['lifecycle'] == 'dispatched'

    # 3) Duplicate record_dispatch for the same already-dispatched item is rejected by GuardJournal.
    dup_event = dict(frame=1010, policy=1, reason='timed_guard', state='active', presses={'j': 1})
    assert journal.record_dispatch(original, dup_event) is False
    assert len(journal.trials) == 1

    # 4) Already-cancelled appointment cannot later be recorded as a real journal trial.
    f2 = Forecast(7, 1050, 1050, 1300, 0.9, 1.0, True)
    short.offer_contact(f2, _FixedMove(7, 120), 1, 1.05, epoch)
    cancelled_item = short.appointment
    short.entered(1060)
    assert journal.opportunity_snapshot()[1]['lifecycle'] == 'cancelled'
    bogus_after_cancel = dict(frame=1050, policy=1, reason='timed_guard', state='active', presses={'j': 1})
    assert journal.record_dispatch(cancelled_item, bogus_after_cancel) is False
    assert len(journal.trials) == 1
    assert journal.opportunity_snapshot()[1]['lifecycle'] == 'cancelled'


def test_journal_eviction_never_swallows_legitimate_scheduled_dispatch():
    """GuardJournal is observability only: trimming/evicting journal metadata never blocks real ShortHorizon dispatch."""
    short = ShortHorizon(frozenset(), ('j',), lambda *a, **kw: None)
    epoch = Event()
    chunks = ChunkRunner()
    short.publish(1, None, guard=GuardPlan(control='j', hold_ms=130, earliest_ms=260, latest_ms=60))
    f = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    short.offer_contact(f, _FixedMove(7, 120), 1, 1.01, epoch)
    due = short.appointment.due
    # Simulate journal metadata eviction/trim while appointment itself is still live and authorized.
    short.guard_journal.trim(2000)
    short.guard_journal._active.clear()
    short.select(_signal(1015, 1, due), epoch, chunks, due, 0.1)
    assert short.appointment is None
    assert chunks.active_controls(due)[0] == {'j'}
    assert len(short.history) == 1 and short.history[-1]['state'] == 'active'


def test_cold_process_imports_have_no_cycle_and_canonical_paths():
    for code in (
        'from src.computer_use.realtime.guard_journal import GuardJournal; assert GuardJournal is not None',
        'from src.computer_use.realtime.horizon_contracts import trial_primary_pressed; assert callable(trial_primary_pressed)',
    ):
        proc = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', code], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
    assert not hasattr(hc_mod, 'GuardJournal')
    assert 'trial_primary_pressed' not in gj_mod.__all__
    assert 'trial_primary_pressed' in hc_mod.__all__


def test_end_on_down_stats_syncs_without_clip_and_returns_isolated_snapshots():
    """Episode.stats() must reflect end-of-tick presses and chunks.clear() without waiting for clip() or mutating prior dicts."""
    clock = [1.0]
    physical: list[tuple[int, str, bool]] = []
    device = NS(verify_reflex=lambda *args: True, check=lambda: None,
                reflex_edge=lambda k, down: physical.append((round(1000 * clock[0]), k, down)))
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=['j', 'q'])
    ep = Episode((1280, 720), None, (), frozenset(), {'j', 'q'})
    writer = DriveScheduler(device, NS(dispatched=lambda *args: None), 0.0, scope,
                            clock=lambda: clock[0], short=ep.short)

    def tick(ms: int):
        clock[0] = ms / 1000.0
        sig = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2,
                     match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None),
                     controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    g = GuardPlan(control='j', companion='q', hold_ms=130, earliest_ms=260, latest_ms=60, interrupt=True)
    ep.short.publish(1, None, guard=g, captured_ms=987)
    writer.pending = (1, Drive(view='pan', keys=[]))
    tick(1000)
    ep.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1150, 1300))
    ep.short.offer_contact(Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True), _FixedMove(7, 120), 1, 1.01, writer.control_epoch)

    # Down edges fire inside tick(1150); stats() immediately reflects executed/pressed without a second tick or clip().
    tick(1150)
    assert physical == [(1150, 'q', True), (1150, 'j', True)]
    at_down = ep.stats()
    assert at_down['guard_opportunities'][-1]['lifecycle'] == 'executed'
    assert at_down['guard_opportunities'][-1]['pressed'] is True
    assert at_down['guard_opportunities'][-1]['trial_state'] == 'active'
    assert at_down['trials'][-1]['state'] == 'active'

    # Clear chunks with NO further ticks (end_on_down): stats() immediately updates to cancelled, without mutating at_down!
    writer.chunks.clear()
    before_clip = ep.stats()
    assert before_clip['guard_opportunities'][-1]['lifecycle'] == 'executed'
    assert before_clip['guard_opportunities'][-1]['trial_state'] == 'cancelled'
    assert before_clip['trials'][-1]['state'] == 'cancelled'
    assert at_down['guard_opportunities'][-1]['trial_state'] == 'active'
    assert at_down['trials'][-1]['state'] == 'active'

    # clip() respects through_frame and does not mutate earlier stats snapshots or alias nested lists.
    bounded = ep.clip(through_frame=1000)
    assert bounded.opportunities == () and bounded.trials == ()
    full_clip = ep.clip()
    assert full_clip.opportunities[0]['lifecycle'] == 'executed'
    assert full_clip.opportunities[0]['trial_state'] == 'cancelled'
    assert before_clip['guard_opportunities'][-1]['trial_state'] == 'cancelled'
    assert at_down['guard_opportunities'][-1]['trial_state'] == 'active'


def test_snapshots_deep_copy_nested_lists_and_dicts_without_aliasing():
    short = ShortHorizon(frozenset(), ('j', 'q', 'e'), lambda *a, **kw: None)
    epoch = Event()
    chunks = ChunkRunner()
    short.publish(1, None, guard=GuardPlan(control='j', hold_ms=130, earliest_ms=260, latest_ms=60))
    counter = MoveCounter(
        beats=[CounterBeat(control='j', companion='q', hold_ms=70),
               CounterBeat(control='e', at_ms=100, hold_ms=65)],
        earliest_ms=270, latest_ms=40, authorized=True,
    )
    f1 = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    short.offer_contact(f1, _FixedMove(7, 120, counter), 1, 1.01, epoch)
    due = short.appointment.due
    sig = NS(seq=1015, captured=due, match=NS(generation=1, resources=(NS(index=0, level=0.8),)))
    short.select(sig, epoch, chunks, due, 0.1)
    chunks.active_controls(due)
    chunks.record_press('j', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    short.history[-1]['yielded'] = {'q': 'player_overlap'}
    short.observe_trial_bars(1450, (NS(index=0, level=0.6),))

    # Mutate every nested field returned by opportunity_snapshot and trial snapshot.
    opp_snap = short.guard_journal.opportunity_snapshot()
    opp_snap[0]['guard_controls'].append('mutated')
    trial_snap = short.guard_journal.snapshot(short.history, 0, 2000)
    trial_snap[0]['guard_controls'].append('mutated')
    trial_snap[0]['presses']['hacked'] = 99
    trial_snap[0]['yielded']['hacked'] = 'mutated'
    trial_snap[0]['bars_before'][0] = -1.0
    trial_snap[0]['bars_after'][0] = -1.0
    trial_snap[0]['bar_deltas'][0] = -99.0

    # Verify internal journal state is completely unpolluted.
    fresh_opp = short.guard_journal.opportunity_snapshot()[0]
    assert fresh_opp['guard_controls'] == ['e', 'j']
    fresh_trial = short.guard_journal.snapshot(short.history, 0, 2000)[0]
    assert fresh_trial['guard_controls'] == ['e', 'j']
    assert fresh_trial['presses'] == {'j': 1}
    assert fresh_trial['yielded'] == {'q': 'player_overlap'}
    assert fresh_trial['bars_before'] == {0: 0.8}
    assert fresh_trial['bars_after'] == {0: 0.6}
    assert fresh_trial['bar_deltas'] == {0: -0.2}

    # Also verify retirement_snapshot deep-copies nested link dicts.
    f2 = Forecast(7, 1050, 1050, 1300, 0.9, 1.0, True)
    short.offer_contact(f2, _FixedMove(7, 120, counter), 1, 1.05, epoch)
    short.publish(2, None, guard=None, captured_ms=1060)
    ret_snap = short.guard_journal.retirement_snapshot()
    ret_snap[0]['cancelled_by']['policy'] = 999
    assert short.guard_journal.retirement_snapshot()[0]['cancelled_by']['policy'] == 2
