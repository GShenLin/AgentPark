"""Portable regressions for per-beat primary/companion press attribution across single, fallback, and multi-beat guards."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.fast_actor.learning import guard_evidence
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime import horizon_contracts
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import trial_primary_press_count, trial_primary_pressed
from src.computer_use.realtime.move_clock import Forecast, GuardFallback, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, CounterFallback, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion


class _FixedMove:
    def __init__(self, number: int, lead_ms: int, counter=None):
        self.number = number
        self.counter = counter
        self._fixed_lead = lead_ms

    def experiment(self, plan, *, available_ms=2000, pending=()):
        return self._fixed_lead


def _make_harness(*, controls=('j', 'e', 'q', 'k', 'f'), stall_on_down_ms: int = 0):
    clock = [1.0]
    physical: list[tuple[int, str, bool]] = []
    player_held: set[str] = set()
    busy_keys: set[str] = set()

    def _edge(key: str, down: bool):
        if down and key in busy_keys:
            raise ControlBusy(f'{key} busy')
        physical.append((round(1000 * clock[0]), key, down))
        if down and stall_on_down_ms:
            clock[0] += stall_on_down_ms / 1000.0

    device = NS(verify_reflex=lambda *args: True, check=lambda: None, reflex_edge=_edge,
                relinquish_reflex=lambda key: None, relative=lambda dx, dy: None)
    inputs = NS(dispatched=lambda *args: None, relinquish=lambda held: None,
                player=NS(shared_state=lambda: (0, frozenset(player_held))))
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls))
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    def tick(ms: int, generation: int = 1):
        clock[0] = ms / 1000.0
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        sig = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0], since=1.0, streak=2,
                     match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    return NS(clock=clock, physical=physical, player=player_held, busy_keys=busy_keys,
              episode=episode, writer=writer, tick=tick)


@pytest.mark.parametrize('case,want,reverse,second,stop,late', [
    ('cancel_before_second', 0, False, 'normal', True, False),
    ('skip_second', 0, False, 'skip', False, False),
    ('only_companion', 0, False, 'busy', False, False),
    ('only_later_primary', 1, False, 'normal', False, True),
    ('both_roles', 1, False, 'normal', False, False),
    ('companion_after_primary_lost', 0, True, 'normal', False, False),
    ('neither', 0, True, 'busy', False, False),
])
def test_multi_beat_reused_key_attributes_primary_presses_per_beat(case, want, reverse, second, stop, late):
    """Synthetic multi-beat role reuse across normal, reverse, cleared, skipped, and busy-second paths."""
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60))
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    ep.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0)
                     for n in (1000, 1010, 1060, 1120, 1150, 1230, 1260, 1330, 1410))

    beats = ([CounterBeat(control='e', hold_ms=60), CounterBeat(control='j', companion='e', at_ms=100, hold_ms=60)]
             if reverse else
             [CounterBeat(control='j', companion='e', hold_ms=60), CounterBeat(control='e', at_ms=100, hold_ms=60)])
    counter = MoveCounter(beats=beats, earliest_ms=240, latest_ms=40, authorized=True)
    f = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    ep.forecasts.append(f)
    sh.offer_contact(f, _FixedMove(7, 120, counter), 1, 1.01, h.writer.control_epoch)

    h.player.add('j')
    if reverse or late:
        h.busy_keys.add('e')
    h.tick(1150)
    early = ep.stats()
    assert not early['guard_opportunities'][-1].get('pressed')

    h.tick(1230)
    h.busy_keys.clear()
    if stop:
        h.writer.chunks.clear()
    if second == 'busy':
        h.busy_keys.add('e')
    if second != 'skip':
        h.tick(1260)
    h.tick(1330)
    h.tick(1410)

    stats = ep.stats()
    clip = ep.clip()
    trial, opp = clip.trials[-1], clip.opportunities[-1]
    _, payload, _ = timeline(clip, max_frames=18)
    coverage = payload['guard_coverage']
    candidate = payload['candidate_phases'][0]

    actual_primary_edges = [
        (t, k) for t, k, down in h.physical if down
        and ((1150 <= t < 1210 and k == beats[0].control) or (1250 <= t < 1310 and k == beats[1].control))
    ]
    assert len(actual_primary_edges) == want
    assert trial['presses'] == {k: sum(1 for _, pk, d in h.physical if d and pk == k) for _, k, d in h.physical if d}
    assert trial_primary_press_count(trial) == want
    assert trial_primary_pressed(trial) is bool(want)
    assert bool(stats['guard_opportunities'][-1]['pressed']) is bool(want)
    assert opp['lifecycle'] == ('executed' if want else 'dispatched_unpressed')
    assert coverage['timed_guard_presses'] == want
    assert coverage['trials_with_press'] == int(bool(want))
    assert candidate['guard_pressed'] is bool(want)


@pytest.mark.parametrize('reverse,want_primary', [(False, 0), (True, 1)])
def test_device_callback_stall_crossing_beat_boundary_keeps_resolved_step_role(reverse, want_primary):
    """A slow device callback whose clock crosses into beat 1 must still keep beat 0's resolved role."""
    h = _make_harness(stall_on_down_ms=110)
    ep, sh = h.episode, h.episode.short
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60))
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    ep.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1150, 1330, 1410))

    beats = ([CounterBeat(control='e', hold_ms=60), CounterBeat(control='j', companion='e', at_ms=100, hold_ms=60)]
             if reverse else
             [CounterBeat(control='j', companion='e', hold_ms=60), CounterBeat(control='e', at_ms=100, hold_ms=60)])
    counter = MoveCounter(beats=beats, earliest_ms=240, latest_ms=40, authorized=True)
    f = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    ep.forecasts.append(f)
    sh.offer_contact(f, _FixedMove(7, 120, counter), 1, 1.01, h.writer.control_epoch)
    h.player.add('j')

    # Beat 0 fires 'e' at 1150; device callback stalls clock to 1260 (inside beat 1), then chunks clear before beat 1.
    h.tick(1150)
    assert h.physical == [(1150, 'e', True)]
    assert round(h.clock[0] * 1000) == 1260
    h.writer.chunks.clear()

    stats = ep.stats()
    clip = ep.clip()
    trial = clip.trials[-1]
    assert trial['presses'] == {'e': 1}
    assert trial_primary_press_count(trial) == want_primary
    assert trial_primary_pressed(trial) is bool(want_primary)
    assert stats['guard_opportunities'][-1]['lifecycle'] == ('executed' if want_primary else 'dispatched_unpressed')
    if want_primary:
        assert trial['primary_presses'] == {'e': 1} and trial['primary_beats'] == [0]
    else:
        assert trial['primary_presses'] == {} and 'primary_beats' not in trial


@pytest.mark.parametrize('mode,want', [
    ('single_normal', 1),
    ('single_companion_only', 0),
    ('fallback_normal', 1),
    ('fallback_companion_only', 0),
    ('multi_fallback_normal', 1),
    ('multi_fallback_companion_reused_key', 0),
])
def test_single_and_fallback_responses_share_same_primary_role_semantics(mode, want):
    h = _make_harness()
    ep, sh = h.episode, h.episode.short
    plan = GuardPlan(control='j', companion='q', hold_ms=90, earliest_ms=240, latest_ms=40,
                     fallback=GuardFallback(control='k', companion='f', hold_ms=85))
    sh.publish(1, None, guard=plan)
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    ep.frames.extend(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1150, 1300))

    counter = None
    if mode.startswith('multi_'):
        counter = MoveCounter(
            beats=[CounterBeat(control='j', companion='q', hold_ms=70),
                   CounterBeat(control='e', at_ms=100, hold_ms=65)],
            earliest_ms=240, latest_ms=40, authorized=True,
            fallback=CounterFallback(control='k', companion='e', hold_ms=85),
        )
    f = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    ep.forecasts.append(f)
    sh.offer_contact(f, _FixedMove(7, 120, counter), 1, 1.01, h.writer.control_epoch)

    if 'fallback' in mode:
        sh.state_reading = (h.writer.control_epoch, 1.145, frozenset({'j'}))
        if 'companion' in mode:
            h.player.add('k')
    elif mode == 'single_companion_only':
        h.player.add('j')

    for ms in (1150, 1190, 1250, 1300):
        h.tick(ms)

    clip = ep.clip()
    trial, opp = clip.trials[-1], clip.opportunities[-1]
    _, payload, _ = timeline(clip, max_frames=18)
    assert trial_primary_press_count(trial) == want
    assert trial_primary_pressed(trial) is bool(want)
    assert opp['lifecycle'] == ('executed' if want else 'dispatched_unpressed')
    assert payload['guard_coverage']['timed_guard_presses'] == want
    assert payload['guard_coverage']['trials_with_press'] == want
    assert payload['candidate_phases'][0]['guard_pressed'] is bool(want)

    # Snapshot deep-copy isolation of primary_presses and primary_beats.
    snap = sh.guard_journal.snapshot(sh.history, 0, 2000)
    snap[0]['primary_presses']['hacked'] = 99
    if 'primary_beats' in snap[0]:
        snap[0]['primary_beats'].append(99)
    fresh = sh.guard_journal.snapshot(sh.history, 0, 2000)[0]
    assert 'hacked' not in fresh['primary_presses']
    assert 99 not in fresh.get('primary_beats', [])


def test_canonical_counter_shared_and_strict_positive_int_validation():
    assert guard_evidence.trial_primary_press_count is horizon_contracts.trial_primary_press_count
    for bad in (True, False, 0, -1, 1.5, '1', None):
        ev_recorded = dict(control='j', presses={'j': 1}, primary_presses={'j': bad})
        assert trial_primary_press_count(ev_recorded) == 0
        assert trial_primary_pressed(ev_recorded) is False
        ev_legacy = dict(control='j', presses={'j': bad})
        assert trial_primary_press_count(ev_legacy) == 0
        assert trial_primary_pressed(ev_legacy) is False
    # Malformed non-dict primary_presses returns 0 and never falls back to raw companion presses.
    assert trial_primary_press_count(dict(control='j', presses={'j': 1}, primary_presses=None)) == 0
    assert trial_primary_press_count(dict(control='j', presses={'j': 1}, primary_presses=['j'])) == 0
    # Valid strict positive int counts cleanly.
    assert trial_primary_press_count(dict(control='j', guard_controls=['e', 'j'], presses={'e': 2}, primary_presses={'e': 1})) == 1


@pytest.mark.parametrize(
    ('event', 'expected'),
    [
        # Missing primary selection (regular & fallback) must never accept arbitrary keys.
        (dict(presses={'j': 1}, primary_presses={'j': 1}), 0),
        (dict(control='', presses={'j': 1}, primary_presses={'j': 1}), 0),
        (dict(used_fallback=True, guard_controls=['j', 'e'], presses={'j': 1}, primary_presses={'j': 1}), 0),
        (dict(used_fallback=True, control='k', guard_controls=['j', 'e'], presses={'j': 1}, primary_presses={'j': 1}), 0),
        # Raw presses missing, empty, wrong key, non-strict-positive-int, or lower than claimed role count.
        (dict(control='j', primary_presses={'j': 1}), 0),
        (dict(control='j', presses={}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'q': 1}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'j': False}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'j': True}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'j': 0}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'j': -1}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'j': 1.0}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'j': '1'}, primary_presses={'j': 1}), 0),
        (dict(control='j', presses={'j': 1}, primary_presses={'j': 2}), 0),
        # Contradicted key is rejected without clamping, while another well-supported primary key is retained.
        (dict(control='j', guard_controls=['j', 'e'], presses={'j': 1, 'e': 1}, primary_presses={'j': 2, 'e': 1}), 1),
        (dict(control='j', guard_controls=['j', 'e'], presses={'e': 1}, primary_presses={'j': 1, 'e': 1}), 1),
        # Valid positive role-attributed cases (subset of raw, second beat, multi-beat, fallback).
        (dict(control='j', companion='e', guard_controls=['j', 'e'], presses={'e': 2}, primary_presses={'e': 1}), 1),
        (dict(control='j', companion='e', guard_controls=['j', 'e'], presses={'e': 1}, primary_presses={'e': 1}), 1),
        (dict(control='j', guard_controls=['j', 'e'], presses={'j': 1, 'e': 1}, primary_presses={'j': 1, 'e': 1}), 2),
        (dict(used_fallback=True, control='k', guard_controls=['j', 'e'], presses={'k': 1}, primary_presses={'k': 1}), 1),
        # Legacy records without primary_presses: unambiguous single/multi/fallback kept; shared companion ambiguous.
        (dict(control='j', companion='q', presses={'j': 1}), 1),
        (dict(control='j', companion='q', guard_controls=['j', 'e'], presses={'j': 1, 'e': 1}), 2),
        (dict(used_fallback=True, control='k', companion='e', guard_controls=['j', 'e'], presses={'k': 1, 'e': 1}), 1),
        (dict(control='j', companion='e', beats=2, guard_controls=['j', 'e'], presses={'e': 1}), 0),
        # Ambiguous shared companion does not suppress an independent primary key on the same legacy record.
        (dict(control='j', companion='e', beats=2, guard_controls=['j', 'e'], presses={'j': 1, 'e': 1}), 1),
    ],
)
def test_primary_press_count_consistency_and_review_alignment(event, expected):
    from src.computer_use.fast_actor.learning.recording_types import Clip

    row = dict(reason='timed_guard', frame=2, move=7, policy=1, predicted_ms=400, state='finished', **event)
    assert trial_primary_press_count(row) == expected
    assert trial_primary_pressed(row) is bool(expected)

    samples = tuple(Sample(n, n * 100, 1, b'', None, None, Motion(), 0) for n in range(1, 10))
    fc = Forecast(7, 2, 200, 400, 0.9, 1.0, True)
    clip = Clip(samples, (), (), (row,), forecasts=(fc,))
    for cap in (None, 18, 10, 14):
        _, payload, _ = timeline(clip, max_frames=cap)
        cov = payload['guard_coverage']
        assert cov['timed_guard_presses'] == expected
        assert cov['trials_with_press'] == int(bool(expected))
        assert payload['candidate_phases'][0]['guard_pressed'] is bool(expected)
