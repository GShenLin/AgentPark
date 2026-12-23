"""Portable offline regressions for per-beat primary vs companion guard yield attribution."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import (
    trial_primary_press_count,
    trial_primary_pressed,
    trial_primary_yield_counts,
)
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, CounterFallback, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion


class _FixedMove:
    def __init__(self, number: int, lead: int, counter=None):
        self.number = number
        self._lead = lead
        self.counter = counter

    def experiment(self, plan, **kwargs):
        return self._lead


def _make_harness(*, on_down_hook=None):
    clock = [0.0]
    player: set[str] = set()
    busy_keys: set[str] = set()
    physical: list[tuple[int, str, bool]] = []
    transfers: list[tuple[int, str]] = []
    controls = ['j', 'k', 'q', 'e', 'f']
    episode = Episode((64, 64), None, (), frozenset(), controls)

    def send(key: str, down: bool):
        if down and on_down_hook is not None:
            on_down_hook(key, clock)
        if down and key in busy_keys:
            raise ControlBusy(f'{key} busy')
        physical.append((round(clock[0] * 1000), key, down))

    device = NS(
        verify_reflex=lambda key, *a: key not in busy_keys,
        check=lambda: None,
        reflex_edge=send,
        relinquish_reflex=lambda key: transfers.append((round(clock[0] * 1000), key)),
        relative=lambda dx, dy: None,
    )
    inputs = NS(
        dispatched=lambda *a: None,
        relinquish=lambda held: None,
        player=NS(shared_state=lambda: (0, frozenset(player))),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=controls)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    def tick(ms: int, generation: int = 1):
        clock[0] = ms / 1000.0
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation,
            offset=None, status_revision=0, cue_levels=(), response_levels=(), cue_edges=(),
        )
        sig = Signal(
            revision=generation, seq=ms, captured=clock[0], arrived=clock[0],
            since=0.0, streak=2, match=match, controls=(),
        )
        writer.tick(sig, generation, Tuning(), lambda: False)

    return NS(
        episode=episode, writer=writer, tick=tick, player=player, busy_keys=busy_keys,
        physical=physical, transfers=transfers, clock=clock,
    )


def _setup_multibeat(h, *, reverse: bool):
    ep, sh = h.episode, h.episode.short
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60))
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    ep.frames.extend(
        Sample(n, n, 1, b'', None, None, Motion(), 0)
        for n in (1000, 1010, 1060, 1120, 1150, 1230, 1260, 1330, 1410)
    )
    beats = [('e', None), ('j', 'e')] if reverse else [('j', 'e'), ('e', None)]
    counter = MoveCounter(
        beats=[CounterBeat(control=k, companion=c, at_ms=100 * i, hold_ms=60) for i, (k, c) in enumerate(beats)],
        earliest_ms=240, latest_ms=40, authorized=True,
    )
    fc = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    ep.forecasts.append(fc)
    sh.offer_contact(fc, _FixedMove(7, 120, counter), 1, 1.01, h.writer.control_epoch)


def _set_block(h, why: str | None, key: str = 'e'):
    h.busy_keys.clear()
    h.player.clear()
    if why == 'occupied':
        h.busy_keys.add(key)
    elif why == 'player_overlap':
        h.player.add(key)


@pytest.mark.parametrize(
    ('case', 'reverse', 'first', 'second', 'stop', 'want_yield', 'want_raw', 'want_press', 'want_phys'),
    [
        ('stop_before_primary', False, 'occupied', None, True, {}, {'e': 'occupied'}, 1,
         [(1150, 'j', True), (1230, 'j', False)]),
        ('occupied_companion_then_pressed_primary', False, 'occupied', None, False, {}, {'e': 'occupied'}, 2,
         [(1150, 'j', True), (1230, 'j', False), (1260, 'e', True), (1330, 'e', False)]),
        ('overlap_companion_then_pressed_primary', False, 'player_overlap', None, False, {}, {'e': 'player_overlap'}, 2,
         [(1150, 'j', True), (1230, 'j', False), (1260, 'e', True), (1330, 'e', False)]),
        ('pressed_primary_then_occupied_companion', True, None, 'occupied', False, {}, {'e': 'occupied'}, 2,
         [(1150, 'e', True), (1230, 'e', False), (1260, 'j', True), (1330, 'j', False)]),
        ('pressed_primary_then_overlap_companion', True, None, 'player_overlap', False, {}, {'e': 'player_overlap'}, 2,
         [(1150, 'e', True), (1230, 'e', False), (1260, 'j', True), (1330, 'j', False)]),
        ('occupied_companion_then_overlap_primary', False, 'occupied', 'player_overlap', False,
         {'player_overlap': 1}, {'e': 'occupied'}, 1, [(1150, 'j', True), (1230, 'j', False)]),
        ('overlap_companion_then_occupied_primary', False, 'player_overlap', 'occupied', False,
         {'occupied': 1}, {'e': 'player_overlap'}, 1, [(1150, 'j', True), (1230, 'j', False)]),
        ('occupied_first_primary', True, 'occupied', None, False,
         {'occupied': 1}, {'e': 'occupied'}, 1,
         [(1260, 'e', True), (1260, 'j', True), (1330, 'e', False), (1330, 'j', False)]),
        ('overlap_second_primary', False, None, 'player_overlap', False,
         {'player_overlap': 1}, {'e': 'player_overlap'}, 1,
         [(1150, 'e', True), (1150, 'j', True), (1230, 'e', False), (1230, 'j', False)]),
        ('control_no_block', False, None, None, False, {}, None, 2,
         [(1150, 'e', True), (1150, 'j', True), (1230, 'e', False), (1230, 'j', False),
          (1260, 'e', True), (1330, 'e', False)]),
    ],
)
def test_multibeat_role_switch_yield_attribution_across_review_modes(
    case, reverse, first, second, stop, want_yield, want_raw, want_press, want_phys,
):
    h = _make_harness()
    _setup_multibeat(h, reverse=reverse)
    _set_block(h, first)
    h.tick(1150)
    h.tick(1230)
    if stop:
        h.writer.chunks.clear()
    _set_block(h, second)
    h.tick(1260)
    h.tick(1330)
    h.tick(1410)

    assert h.physical == want_phys
    clip = h.episode.clip()
    trial = clip.trials[-1]
    assert trial.get('yielded') == want_raw
    assert trial_primary_yield_counts(trial) == want_yield
    assert trial_primary_press_count(trial) == want_press
    assert trial_primary_pressed(trial) is (want_press > 0)

    for cap in (None, 18, 10, 14):
        view = clip if cap != 14 else clip.after(1000)
        _, payload, _ = timeline(view, max_frames=cap)
        cov = payload['guard_coverage']
        assert cov.get('yielded_primary', {}) == want_yield
        assert cov['timed_guard_presses'] == want_press
        assert cov['trials_with_press'] == (1 if want_press else 0)
        cand = payload['candidate_phases'][0]
        outcome = cand.get('guard_outcome', {})
        assert outcome.get('yielded') == want_raw
        assert outcome.get('yielded_primary', {}) == want_yield


def test_per_tick_repeat_requests_and_held_transfer_vs_overlap_are_distinct_and_deduplicated():
    # 1) Repeated ticks in one beat count once (no per-tick inflation, even if reason changes while still unpressed).
    h1 = _make_harness()
    _setup_multibeat(h1, reverse=True)
    h1.busy_keys.add('e')
    for ms in (1150, 1160, 1170, 1180):
        h1.tick(ms)
    h1.busy_keys.clear()
    h1.player.add('e')
    h1.tick(1190)
    h1.player.clear()
    for ms in (1230, 1260, 1330, 1410):
        h1.tick(ms)
    t1 = h1.episode.clip().trials[-1]
    assert trial_primary_yield_counts(t1) == {'occupied': 1}
    assert t1['primary_yielded'] == [{'beat': 0, 'control': 'e', 'reason': 'occupied'}]

    # 2) Held primary transferred mid-beat stays transferred_to_player across remaining ticks of beat 0,
    #    while a second primary beat blocked by player records player_overlap on beat 1.
    h2 = _make_harness()
    ep2, sh2 = h2.episode, h2.episode.short
    sh2.publish(1, None, guard=GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60))
    h2.writer.pending = (1, Drive(view='pan', keys=[]))
    h2.tick(1000)
    ep2.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1150, 1260, 1410))
    same_key_counter = MoveCounter(
        beats=[
            CounterBeat(control='e', at_ms=0, hold_ms=60),
            CounterBeat(control='e', at_ms=100, hold_ms=60),
        ],
        earliest_ms=240, latest_ms=40, authorized=True,
    )
    fc = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    ep2.forecasts.append(fc)
    sh2.offer_contact(fc, _FixedMove(7, 120, same_key_counter), 1, 1.01, h2.writer.control_epoch)
    h2.tick(1150)
    h2.player.add('e')
    for ms in (1170, 1180, 1190, 1230, 1260, 1280, 1330, 1410):
        h2.tick(ms)
    t2 = ep2.clip().trials[-1]
    assert h2.transfers == [(1170, 'e')]
    assert h2.physical == [(1150, 'e', True)]
    assert t2['yielded'] == {'e': 'transferred_to_player'}
    assert trial_primary_press_count(t2) == 1
    assert trial_primary_yield_counts(t2) == {'transferred_to_player': 1, 'player_overlap': 1}
    _, payload2, _ = timeline(ep2.clip(), max_frames=18)
    assert payload2['guard_coverage']['yielded_primary'] == {'transferred_to_player': 1, 'player_overlap': 1}
    assert payload2['guard_coverage']['trials_with_press'] == 1

    # 3) Companion held then transferred at beat end (gap) never counts as primary yield;
    #    beat 1 primary overlap still reports player_overlap, and clean beat 1 reports {}.
    for hold_into_beat1, want_cov in ((False, {}), (True, {'player_overlap': 1})):
        h3 = _make_harness()
        _setup_multibeat(h3, reverse=False)
        h3.tick(1150)
        h3.player.add('e')
        h3.tick(1230)  # beat 0 ended -> active_step_roles is empty, companion hold transfers to player
        if not hold_into_beat1:
            h3.player.clear()
        for ms in (1260, 1330, 1410):
            h3.tick(ms)
        t3 = h3.episode.clip().trials[-1]
        assert h3.transfers == [(1230, 'e')]
        assert t3['yielded'] == {'e': 'transferred_to_player'}
        assert trial_primary_yield_counts(t3) == want_cov
        _, p3, _ = timeline(h3.episode.clip(), max_frames=18)
        assert p3['guard_coverage'].get('yielded_primary', {}) == want_cov


@pytest.mark.parametrize(
    ('mode', 'block_key', 'block_why', 'want_yield'),
    [
        ('single', 'q', 'occupied', {}),
        ('single', 'j', 'player_overlap', {'player_overlap': 1}),
        ('single_transfer_primary', 'j', 'transfer_on_finish', {'transferred_to_player': 1}),
        ('single_transfer_companion', 'q', 'transfer_on_finish', {}),
        ('fallback', 'f', 'occupied', {}),
        ('fallback', 'k', 'occupied', {'occupied': 1}),
        ('multi_fallback', 'e', 'occupied', {}),
        ('multi_fallback', 'k', 'player_overlap', {'player_overlap': 1}),
    ],
)
def test_single_and_fallback_yield_roles_and_snapshot_isolation(mode, block_key, block_why, want_yield):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    plan = GuardPlan(
        control='j', companion='q', hold_ms=60, earliest_ms=240, latest_ms=40,
        fallback=GuardFallback(control='k', companion='f', hold_ms=60),
    )
    sh.publish(1, None, guard=plan)
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    ep.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1150, 1230, 1300))

    counter = None
    if mode == 'multi_fallback':
        counter = MoveCounter(
            beats=[CounterBeat(control='j', companion='q', hold_ms=60),
                   CounterBeat(control='e', at_ms=100, hold_ms=60)],
            earliest_ms=240, latest_ms=40, authorized=True,
            fallback=CounterFallback(control='k', companion='e', hold_ms=60),
        )
    fc = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    ep.forecasts.append(fc)
    sh.offer_contact(fc, _FixedMove(7, 120, counter), 1, 1.01, h.writer.control_epoch)

    if 'fallback' in mode:
        sh.state_reading = (h.writer.control_epoch, 1.145, frozenset({'j'}))
    if block_why != 'transfer_on_finish':
        _set_block(h, block_why, key=block_key)
    h.tick(1150)
    if block_why == 'transfer_on_finish':
        h.player.add(block_key)
    h.tick(1230)
    h.tick(1300)

    clip = ep.clip()
    trial = clip.trials[-1]
    assert trial_primary_yield_counts(trial) == want_yield
    _, payload, _ = timeline(clip, max_frames=18)
    assert payload['guard_coverage'].get('yielded_primary', {}) == want_yield

    # Snapshot deep-copy isolation of primary_yielded nested list/dicts.
    snap = sh.guard_journal.snapshot(sh.history, 0, 2000)
    snap[0]['primary_yielded'].append({'beat': 5, 'control': 'j', 'reason': 'tampered'})
    if snap[0]['primary_yielded']:
        snap[0]['primary_yielded'][0]['reason'] = 'tampered'
    fresh = sh.guard_journal.snapshot(sh.history, 0, 2000)[0]
    assert fresh['primary_yielded'] == trial['primary_yielded']
    assert all(row['reason'] != 'tampered' for row in fresh['primary_yielded'])


@pytest.mark.parametrize(('reverse', 'want_yield'), [(False, {}), (True, {'occupied': 1})])
def test_slow_device_busy_callback_crossing_beat_boundary_keeps_resolved_step_role(reverse, want_yield):
    stalled = [False]

    def stall_and_fail(key: str, clock: list[float]):
        if key == 'e' and not stalled[0]:
            stalled[0] = True
            clock[0] += 0.110  # Jump 110ms across beat 0 -> beat 1 boundary before raising ControlBusy
            raise ControlBusy('e busy after slow callback')

    h = _make_harness(on_down_hook=stall_and_fail)
    _setup_multibeat(h, reverse=reverse)
    h.tick(1150)
    h.writer.chunks.clear()
    h.tick(1330)

    trial = h.episode.clip().trials[-1]
    assert trial.get('yielded') == {'e': 'occupied'}
    assert trial_primary_yield_counts(trial) == want_yield
    _, payload, _ = timeline(h.episode.clip(), max_frames=18)
    assert payload['guard_coverage'].get('yielded_primary', {}) == want_yield
