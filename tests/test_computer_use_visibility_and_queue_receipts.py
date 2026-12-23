"""Offline regression tests for live state-change delivery clocks, ledger consumption, and queued chunk receipts."""
from __future__ import annotations

from threading import Condition
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.gauge import GaugeReading
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.visual_events import ConfirmedStateChange
from tests.test_computer_use_live_cadence import RULES, gauge_entry, scheduler_fixture

CONTROLS = ['w', 'a', 's', 'd', 'space', 'ctrl', 'shift', 'mouse_left', 'mouse_right']
GUARD = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)
ACTION = ActionChunk(steps=[ChunkAction(control='space', at_ms=0, duration_ms=60)])
DELAYED = ActionChunk(steps=[ChunkAction(control='space', at_ms=120, duration_ms=60)])
CUES = [ColorCue(**{**RULES[0], 'hold_ms': 180, 'recovery_ms': 60, 'cooldown_ms': 50})]


def _sig(seq: int, t: float, gen: int, *, status_revision: int = 0, cue_edges=(), gauge=None) -> Signal:
    return Signal(
        revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
        match=DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None,
            status_revision=status_revision, cue_edges=cue_edges, gauge=gauge,
        ),
        controls=(),
    )


class _Harness:
    def __init__(self, *, with_short: bool = True, origin: float = 0.0) -> None:
        self.writer, self.edges, _ = scheduler_fixture()
        self.writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=128, height=72), controls=CONTROLS)
        self.ep = Episode((128, 72), None, (), frozenset(), CONTROLS) if with_short else None
        if self.ep is not None:
            self.ep.short.standby_guard = GUARD
            self.writer.short = self.ep.short
        else:
            self.writer.short = None
        self.origin = origin
        self.writer.origin = origin
        self.now_ms = 0
        self.writer.clock = lambda: self.origin + self.now_ms / 1000.0
        self.writer.feedback.clock = self.writer.clock
        self.engine = NS(condition=Condition())
        self.gen = 0

    def policy(self, drive: Drive, source: int, observed_ms: int) -> None:
        self.gen += 1
        if self.ep is not None:
            self.ep.short.publish(self.gen, None, guard=GUARD, captured_ms=observed_ms)
        self.writer.pending = (self.gen, drive)
        self.writer.pending_source = (source, True)
        self.writer.pending_observed_ms = observed_ms

    def tick(self, ms: int, *, frame: int, status: int = 0, cue: bool = False, gauge=None,
             cancelled=None) -> Signal:
        self.now_ms = ms
        sig = _sig(
            frame, self.origin + ms / 1000.0, self.gen,
            status_revision=status, cue_edges=(CueEdge(0),) if cue else (), gauge=gauge,
        )
        with self.engine.condition:
            self.writer.tick(sig, 1, Tuning(), cancelled or (lambda: False))
        return sig

    def hit(self, confirmed_ms: int, *, frame: int, gen: int, onset: int, onset_ms: int, notice_ms: int) -> None:
        assert self.ep is not None
        self.now_ms = notice_ms
        loss = Loss(onset, onset_ms, confirmed_ms, 0.55, 0.4625)
        with self.engine.condition:
            self.ep._on_confirmed_loss(
                loss, _sig(frame, self.origin + confirmed_ms / 1000.0, gen), gen, self.writer, self.engine,
            )

    def downs(self) -> list[str]:
        return [e[0] for e in self.edges if len(e) == 2 and e[1] is True]


@pytest.mark.parametrize('cost', [0, 1, 27])
@pytest.mark.parametrize(('with_short', 'origin'), [(True, 0.0), (False, 0.0), (False, 11.25)])
def test_status_change_uses_live_delivery_clock_after_tick_entry(cost: int, with_short: bool, origin: float):
    h = _Harness(with_short=with_short, origin=origin)
    h.policy(Drive(view='pan', keys=[]), 10, 100)
    h.tick(200, frame=20)
    h.policy(Drive(view='pan', keys=[], chunk=DELAYED, chunk_requires_unchanged=True), 26, 260)
    h.tick(350, frame=35)

    h.now_ms = 420
    sig = _sig(40, origin + 0.400, h.gen, status_revision=1)

    def advance_before_status() -> bool:
        h.now_ms = 420 + cost
        return False

    with h.engine.condition:
        h.writer.tick(sig, 1, Tuning(), advance_before_status)

    snap = h.writer.state_snapshot()
    timing = snap['policy_timing']
    row = timing['confirmed_changes'][0]
    skip = timing['skipped_chunk']
    wait = snap['chunk_waits'][-1]
    ledger = list(h.writer.visual.state_changes)

    assert not h.downs()
    assert timing['chunk_outcome'] == 'skipped_state_changed'
    assert row['phase'] == 'before_first_press'
    assert all(item['confirmed_ms'] == 400 for item in (row, skip, wait))
    assert [item['received_ms'] for item in (row, skip, wait)] == [420 + cost] * 3
    assert len(ledger) == 1
    assert ledger[0].received_ms == 420 + cost
    if h.ep is not None:
        assert timing == h.ep.short.receipts[2].report()['dispatch']['timing']


def test_status_change_does_not_retroactively_cancel_started_chunk():
    h = _Harness(with_short=True, origin=0.0)
    h.policy(Drive(view='pan', keys=[]), 10, 100)
    h.tick(200, frame=20)
    h.policy(Drive(view='pan', keys=[], chunk=ACTION, chunk_requires_unchanged=True), 26, 260)
    h.tick(350, frame=35)
    assert h.downs() == ['space']

    h.now_ms = 390
    sig = _sig(39, 0.370, h.gen, status_revision=1)

    def advance_clock() -> bool:
        h.now_ms = 397
        return False

    with h.engine.condition:
        h.writer.tick(sig, 1, Tuning(), advance_clock)

    timing = h.writer.state_snapshot()['policy_timing']
    assert timing['chunk_outcome'] == 'started'
    assert timing['first_chunk_press_ms'] == 350
    assert 'skipped_chunk' not in timing
    assert timing['confirmed_changes'][0]['phase'] == 'after_first_press'
    assert timing['confirmed_changes'][0]['confirmed_ms'] == 370
    assert timing['confirmed_changes'][0]['received_ms'] == 397


@pytest.mark.parametrize('when', ['early', 'late'])
@pytest.mark.parametrize('supplied', [False, True])
@pytest.mark.parametrize('count', [1, 2])
def test_direct_ledger_consumption_does_not_fabricate_clock_or_duplicate_entries(
    when: str, supplied: bool, count: int,
):
    h = _Harness(with_short=True, origin=0.0)
    h.policy(Drive(view='pan', keys=[]), 10, 100)
    h.tick(200, frame=20)
    expected_ms = (325 if when == 'early' else 380) if supplied else None

    def insert_ledger_entries() -> None:
        h.now_ms = 325 if when == 'early' else 380
        h.writer.visual.record_state_change(ConfirmedStateChange(
            kind='damage', frame=31, policy=1, onset_frame=30, onset_ms=300,
            confirmed_ms=310, received_ms=expected_ms,
        ))
        if count == 2:
            h.writer.visual.record_state_change(ConfirmedStateChange(
                kind='damage', frame=32, policy=1, onset_frame=31, onset_ms=310,
                confirmed_ms=320, received_ms=expected_ms,
            ))

    if when == 'early':
        insert_ledger_entries()
    h.policy(Drive(view='pan', keys=[], chunk=DELAYED, chunk_requires_unchanged=True), 26, 260)
    h.tick(350, frame=35)
    if when == 'late':
        insert_ledger_entries()
    h.tick(420, frame=42)

    snap = h.writer.state_snapshot()
    timing = snap['policy_timing']
    row = timing['confirmed_changes'][0]
    skip = timing['skipped_chunk']
    wait = snap['chunk_waits'][-1]
    ledger = list(h.writer.visual.state_changes)

    assert not h.downs()
    assert timing['chunk_outcome'] == 'skipped_state_changed'
    assert row['phase'] == ('before_activation' if when == 'early' else 'before_first_press')
    assert len(ledger) == count
    assert len(timing['confirmed_changes']) == count
    assert all(item['confirmed_ms'] == 310 for item in (row, skip, wait))
    assert ledger[0].received_ms == expected_ms
    if expected_ms is None:
        assert all('received_ms' not in item for item in (row, skip, wait))
    else:
        assert [item['received_ms'] for item in (row, skip, wait)] == [expected_ms] * 3
    assert timing == h.ep.short.receipts[2].report()['dispatch']['timing']


@pytest.mark.parametrize('same_tick', [False, True])
@pytest.mark.parametrize('reason', [
    'waiting', 'cancelled', 'superseded', 'gauge', 'expired', 'skipped_state_changed',
    'terminal', 'observation_lost', 'started', 'no_press', 'terminal_started', 'observation_lost_started',
])
def test_queued_original_chunk_outcomes_and_renewal_immutability(same_tick: bool, reason: str):
    h = _Harness(with_short=True, origin=0.0)
    h.policy(Drive(view='pan', keys=[], cues=CUES), 10, 100)
    h.tick(200, frame=20)
    if not same_tick:
        h.tick(250, frame=25, cue=True)
    h.policy(
        Drive(
            view='pan', keys=[], cues=CUES, chunk=ACTION, chunk_requires_unchanged=True,
            on_gauge=gauge_entry().on_gauge, chunk_wait_ms=40 if reason == 'expired' else None,
        ),
        26, 260,
    )
    h.tick(350, frame=35, cue=same_tick)

    start_snap = h.writer.state_snapshot()
    assert start_snap['chunk_waits'][0]['state'] == 'waiting'
    assert start_snap['chunk_waits'][0]['policy'] == 2
    assert start_snap['policy_timing']['chunk_outcome'] == 'waiting'

    first_free = 590 if same_tick else 490

    def retire(at_ms: int, kind: str) -> None:
        h.now_ms = at_ms
        sig = _sig(at_ms // 10, at_ms / 1000.0, 2)
        with h.engine.condition:
            if kind.startswith('terminal'):
                retired = h.writer.retire_stale_actions_for_terminal_view(sig)
                for gen in retired:
                    h.ep.short.retire_stale_policy(gen, reason='prior_terminal_view')
            else:
                retired = h.writer.retire_combat_policy(sig)
                for gen in retired:
                    h.ep.short.retire_combat_observation(gen)
        assert retired == (2,)
        assert h.writer.chunks.base is None

    def renew(at_ms: int) -> None:
        h.policy(Drive(view='pan', keys=[]), at_ms // 10, at_ms)
        h.tick(at_ms + 10, frame=at_ms // 10 + 1)

    if reason == 'waiting':
        pass
    elif reason == 'cancelled':
        h.writer.release()
    elif reason == 'superseded':
        renew(400)
    elif reason == 'gauge':
        h.tick(410, frame=41, gauge=GaugeReading(0.93, True, 0.39))
    elif reason == 'expired':
        h.tick(420, frame=42)
    elif reason == 'skipped_state_changed':
        h.hit(310, frame=31, gen=1, onset=30, onset_ms=300, notice_ms=390)
    elif reason in ('terminal', 'observation_lost'):
        retire(400, reason)
    else:
        h.tick(first_free - 70, frame=(first_free - 70) // 10)
        if reason == 'no_press':
            h.ep.short.state_reading = (h.writer.control_epoch, first_free / 1000.0, frozenset({'space'}))
        h.tick(first_free, frame=first_free // 10)
        if reason in ('terminal_started', 'observation_lost_started'):
            retire(first_free + 10, reason)
        else:
            h.tick(first_free + 90, frame=(first_free + 90) // 10)

    before = h.ep.short.receipts[2].report()['dispatch']['timing']
    slot = h.writer.state_snapshot()['chunk_waits'][0]
    if reason in ('terminal', 'observation_lost', 'terminal_started', 'observation_lost_started'):
        renew(690)
    after = h.ep.short.receipts[2].report()['dispatch']['timing']
    stats_entry = next(item for item in h.writer.stats()['policy_timings'] if item['policy'] == 2)

    pressed = reason in ('started', 'terminal_started', 'observation_lost_started')
    expected = 'started' if pressed else ('cancelled' if reason == 'terminal' else reason)
    expected_slot = 'started' if reason == 'no_press' else expected

    assert stats_entry == after
    assert before == after
    assert ('space' in h.downs()) == pressed
    assert ('first_chunk_press_ms' in before) == pressed
    if pressed:
        assert before['first_chunk_press_ms'] == first_free
    assert slot['state'] == expected_slot
    assert before['chunk_outcome'] == expected


def test_same_tick_zero_wait_budget_expires_immediately_in_timing():
    h = _Harness(with_short=True, origin=0.0)
    h.policy(Drive(view='pan', keys=[], cues=CUES), 10, 100)
    h.tick(200, frame=20)
    h.policy(Drive(view='pan', keys=[], cues=CUES, chunk=ACTION, chunk_wait_ms=0), 26, 260)
    h.tick(350, frame=35, cue=True)

    snap = h.writer.state_snapshot()
    assert 'space' not in h.downs()
    assert 'a' in h.downs()
    assert snap['chunk_waits'][0]['state'] == 'expired'
    assert snap['policy_timing']['chunk_outcome'] == 'expired'
    assert snap['policy_timing'] == h.ep.short.receipts[2].report()['dispatch']['timing']
