"""Offline regressions for in-window overlap yields, companion-last expiry, and read-only snapshots."""
from __future__ import annotations

from math import inf, nextafter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.drive import Drive, DriveMatch, DriveScheduler
from src.computer_use.realtime.horizon_contracts import trial_first_primary_pressed
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, MoveCounter, Prefix
from src.computer_use.realtime.move_playbook import CounterBeat
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon


AREA = Box(x=0, y=0, width=24, height=24)


def _chunk(key: str, hold_ms: int = 45) -> ActionChunk:
    return ActionChunk(steps=[ChunkAction(control=key, duration_ms=hold_ms)], preempt_movement=True)


class _Lab:
    def __init__(self, *, previous: str | None = None, companion: str | None = 'd', coop: bool = True):
        self.t = 0.89
        self.downs: list[tuple[float, str, str]] = []
        self.events: list[tuple[float, str, object]] = []
        self.player: set[str] = set()
        self.hook = lambda _stage, _key: None
        self.companion = companion
        controls = ['k', 'd', 'r', 'e', 'j', 'w', 'a']
        scope = NS(max_ms=None, area=AREA, controls=controls)
        self.short = ShortHorizon(frozenset(), controls, lambda *_, **kw: None)
        inputs = NS(
            dispatched=self._dispatch,
            relinquish=lambda *_: None,
            player=NS(shared_state=self._shared) if coop else None,
        )
        dev = NS(
            verify_reflex=self._verify,
            reflex_edge=self._edge,
            check=lambda: None,
            relinquish_reflex=self._transfer,
        )
        self.w = DriveScheduler(dev, inputs, 0.0, scope, clock=lambda: self.t, short=self.short)
        guard = GuardPlan(control='k', companion=companion, hold_ms=60, earliest_ms=180, latest_ms=65)
        self.short.publish(3, None, guard=guard)
        self.w.pending = (3, Drive(view='pan', keys=[], chunk=_chunk(previous) if previous else None))

    def _shared(self):
        self.hook('read', '')
        self.events.append((self.t, 'player', tuple(sorted(self.player))))
        return 0, frozenset(self.player)

    def _verify(self, key, *_):
        ok = self.hook('verify', key) is not False
        self.events.append((self.t, 'verify', (key, ok)))
        return ok

    def _edge(self, key, down):
        start = self.t
        owner = self.w.chunks.reflex
        self.events.append((self.t, 'call', (key, down)))
        self.hook('down' if down else 'up', key)
        if down:
            self.downs.append((start, key, owner.reason if owner else 'base'))

    def _transfer(self, key):
        self.events.append((self.t, 'transfer', key))

    def _dispatch(self, _edge, _ms, down):
        self.events.append((self.t, 'held', tuple(sorted(down))))
        self.hook('dispatch', '')

    def tick(self, t: float, seq: int | None = None, *, gen: int = 3):
        self.t = t
        seq = round(t * 1000) if seq is None else seq
        cap = min(t, seq / 1000)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None)
        sig = Signal(revision=1, seq=seq, captured=cap, arrived=cap, since=0.89, streak=2, match=match, controls=())
        self.w.tick(sig, 1, Tuning(), lambda: False)

    def offer(self, *, multi: bool):
        self.t = 1.097
        counter = (
            MoveCounter(
                beats=[
                    CounterBeat(control='k', companion=self.companion, hold_ms=60),
                    CounterBeat(control='r', at_ms=100, hold_ms=60),
                ],
                earliest_ms=180,
                latest_ms=65,
                authorized=True,
            )
            if multi else None
        )
        prefix = Prefix(source='synth', width=4, height=4, lead_ms=164, threshold=0.8, features='01' * 64)
        move = Move(number=3, name='offline', prefixes=[prefix], counter=counter)
        self.short.offer_contact(
            Forecast(3, 1000, 1000, 1164, 0.8, 1.0, False),
            move, 3, 1.0, self.w.control_epoch, age_ms=97,
        )
        assert self.short.appointment is not None
        return self.short.appointment

    def snap(self):
        ms = round(self.t * 1000)
        trial = self.w.trials_at(2000, through_ms=ms)[0]
        op = self.short.guard_journal.opportunity_snapshot_at(through_ms=ms)[0]
        return NS(
            t=self.t,
            down=sorted(self.w.down),
            stop=self.w.stop_reason,
            active=self.w.chunks.reflex.reason if self.w.chunks.reflex else None,
            state=trial['state'],
            yielded=dict(trial.get('yielded', {})),
            primary_yielded=list(trial.get('primary_yielded', [])),
            primary_beats=list(trial.get('primary_beats', [])),
            life=op['lifecycle'],
            pressed=op.get('pressed'),
        )


def _run_ordered(mode: str, boundary: str, multi: bool, companion: str | None = 'd'):
    overlap = mode in ('read_then_up', 'read_then_transfer', 'late_read', 'player_slow_aux', 'player_takes_aux')
    retrigger = mode in ('held_slow_aux', 'held_takes_aux', 'held_slow_record')
    previous = 'e' if mode == 'read_then_up' else ('k' if retrigger or mode == 'read_then_transfer' else None)
    lab = _Lab(previous=previous, companion=companion, coop=mode != 'solo_refused')
    lab.tick(1.095)
    app = lab.offer(multi=multi)
    finish = {'equal': app.end, 'ulp': nextafter(app.end, inf), 'late': 1.101}[boundary]
    if overlap:
        lab.player.add('k')
    fired = []

    def lag(stage: str, key: str):
        if fired:
            return
        hit = (
            (mode == 'read_then_up' and (stage, key) == ('up', 'e'))
            or (mode == 'read_then_transfer' and stage == 'read'
                and any(e == (1.098, 'player', ('k',)) for e in lab.events))
            or (mode == 'late_read' and stage == 'read')
            or (mode in ('player_slow_aux', 'player_takes_aux', 'held_slow_aux', 'held_takes_aux')
                and (stage, key) == ('down', 'd'))
            or (mode == 'held_slow_record' and stage == 'dispatch' and 'd' in lab.w.down)
            or (mode == 'solo_refused' and (stage, key) == ('verify', 'k'))
            or (mode in ('primary_success', 'busy') and (stage, key) == ('down', 'k'))
        )
        if hit:
            fired.append((stage, key))
            lab.t = finish
            if mode in ('player_takes_aux', 'held_takes_aux'):
                lab.player.add('d')
            if mode == 'solo_refused':
                return False
            if mode == 'busy':
                raise ControlBusy('simulated busy')

    lab.hook = lag
    lab.tick(1.098, 1095)
    assert fired
    first = lab.snap()
    lab.hook = lambda *_: None
    if lab.w.stop_reason:
        lab.w.release()
    else:
        lab.tick(1.108)
        lab.player.clear()
        lab.tick(1.170)
        lab.tick(1.205)
        lab.tick(1.303)
    final = lab.snap()
    measured = trial_first_primary_pressed(lab.short.history[0])
    events = list(lab.events)
    downs = list(lab.downs)
    lab.w.release()
    return NS(end=app.end, first=first, final=final, measured=measured, events=events, downs=downs)


@pytest.mark.parametrize('mode', ['read_then_up', 'read_then_transfer', 'late_read'])
@pytest.mark.parametrize('boundary', ['equal', 'ulp', 'late'])
@pytest.mark.parametrize('multi', [False, True])
@pytest.mark.parametrize('companion', [None, 'd'])
def test_in_window_overlap_survives_slow_release_while_late_first_read_expires(
    mode: str, boundary: str, multi: bool, companion: str | None,
):
    res = _run_ordered(mode, boundary, multi, companion=companion)
    ontime = boundary == 'equal'
    guard_downs = [k for _, k, why in res.downs if why == 'timed_guard']
    assert 'k' not in guard_downs and not res.measured
    keep_next = multi and (mode != 'late_read' or ontime)
    assert guard_downs.count('r') == int(keep_next)
    assert res.final.primary_beats == ([1] if keep_next else [])
    assert (res.final.life == 'executed') == keep_next
    if mode in ('read_then_up', 'read_then_transfer'):
        assert res.first.yielded.get('k') == 'player_overlap'
        assert any(item.get('beat') == 0 for item in res.first.primary_yielded)
    if not ontime and not keep_next:
        assert res.first.active is None and res.first.state == 'expired'
        assert res.first.life == 'dispatched_unpressed' and not res.first.pressed
        assert 'd' not in res.first.down


@pytest.mark.parametrize('mode', [
    'player_slow_aux', 'player_takes_aux', 'held_slow_aux', 'held_takes_aux',
    'held_slow_record', 'primary_success', 'busy', 'solo_refused',
])
@pytest.mark.parametrize('boundary', ['equal', 'ulp', 'late'])
@pytest.mark.parametrize('multi', [False, True])
def test_companion_last_overdue_retires_and_releases_or_transfers_immediately(
    mode: str, boundary: str, multi: bool,
):
    res = _run_ordered(mode, boundary, multi, companion='d')
    guard_downs = [k for _, k, why in res.downs if why == 'timed_guard']
    if mode == 'solo_refused':
        assert res.first.stop == 'control_conflict' and not res.final.down and 'k' not in guard_downs
        return
    ontime = boundary == 'equal'
    success = mode == 'primary_success'
    keep_next = multi and (success or mode in ('player_slow_aux', 'player_takes_aux', 'busy'))
    assert ('k' in guard_downs) == success and res.measured == success
    assert guard_downs.count('r') == int(keep_next)
    if not ontime and not success and not keep_next:
        assert res.first.active is None and res.first.state == 'expired'
        assert res.first.life == 'dispatched_unpressed' and not res.first.pressed
        assert 'd' not in res.first.down
        if mode in ('player_takes_aux', 'held_takes_aux'):
            transfers = [(t, k) for t, act, k in res.events if act == 'transfer' and k == 'd']
            assert transfers == [(res.first.t, 'd')]
            assert not any(act == 'call' and payload == ('d', False) for _, act, payload in res.events)


@pytest.mark.parametrize('scenario', ['held_single', 'held_multi', 'overlap_single', 'overlap_multi', 'started_multi'])
@pytest.mark.parametrize('boundary', ['equal', 'ulp', 'late'])
@pytest.mark.parametrize('advance', ['between', 'same'])
@pytest.mark.parametrize('takeover', [False, True])
def test_readonly_snapshots_and_takeover_omit_expired_guards_while_preserving_real_holds(
    scenario: str, boundary: str, advance: str, takeover: bool,
):
    held = scenario.startswith('held')
    multi = scenario.endswith('multi')
    lab = _Lab(previous='k' if held else None, companion='d' if scenario == 'held_multi' else None)
    lab.tick(1.095)
    app = lab.offer(multi=multi)
    if scenario.startswith('overlap'):
        lab.player.add('k')
    lab.tick(1.098, 1095)

    t = {'equal': app.end, 'ulp': nextafter(app.end, inf), 'late': 1.102}[boundary]
    if advance == 'same':
        lab.tick(t, 1095)
    else:
        lab.t = t

    prior = lab.snap()
    ev_before = len(lab.events)
    live_snap = lab.w.state_snapshot()
    rev_snap = lab.w.review_snapshot(t)
    post = lab.snap()
    read_events = lab.events[ev_before:]

    # Snapshots stay strictly read-only and consistent with each other.
    assert prior == post
    assert all(act == 'player' for _, act, _ in read_events)
    for key in ('active_chunk', 'active_reaction', 'held', 'last_reflex'):
        assert live_snap.get(key) == rev_snap.get(key)
    assert rev_snap['held'] == prior.down
    if scenario == 'held_multi':
        assert 'd' in rev_snap['held']

    expected_live = t <= app.end or scenario == 'started_multi' or scenario == 'overlap_multi'
    assert (rev_snap.get('active_chunk') == 'reflex:timed_guard') == expected_live
    assert bool(rev_snap.get('active_reaction')) == expected_live
    if expected_live and multi:
        pending = [item['control'] for item in rev_snap['active_reaction'].get('pending_controls', [])]
        assert pending == ['r']

    # Even if take_over_frame is supplied for an already-expired guard, policy activation records expired, not withdrawn.
    if takeover:
        lab.w.take_over_frame = 1000
    lab.t = 1.103
    lab.short.publish(4, None)
    lab.w.pending = (4, Drive(view='pan', keys=[]))
    lab.tick(1.104, 1104, gen=4)
    after = lab.snap()
    if not expected_live:
        assert after.state == 'expired'
    elif takeover and scenario in ('started_multi', 'overlap_multi'):
        assert after.state == 'withdrawn'
    lab.w.release()
