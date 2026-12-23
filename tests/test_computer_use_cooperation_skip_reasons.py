"""Portable offline regressions for preserving withheld skip reasons across continuous ticks and beats."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.horizon_contracts import trial_primary_yield_counts
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion

_CONTROLS = ('w', 'a', 's', 'd', 'j', 'k', 'e', 'mouse_left')


def _make_run():
    clock = [0.0]
    player: set[str] = set()
    verify_blocked: set[str] = set()
    busy_on_send: set[str] = set()
    physical: list[tuple[int, str, bool]] = []
    transfers: list[tuple[int, str]] = []
    checks: list[tuple[int, str, bool]] = []
    attempts: list[tuple[int, str, bool]] = []
    episode = Episode((128, 128), None, (), frozenset(), set(_CONTROLS))
    episode.short.directions = STANDARD

    def verify(key: str, *_args) -> bool:
        ok = key not in verify_blocked
        checks.append((round(clock[0] * 1000), key, ok))
        return ok

    def send(key: str, down: bool) -> None:
        attempts.append((round(clock[0] * 1000), key, down))
        if down and key in busy_on_send:
            raise ControlBusy(f'{key} busy')
        physical.append((round(clock[0] * 1000), key, down))

    device = NS(
        verify_reflex=verify,
        check=lambda: None,
        relative=lambda dx, dy: None,
        reflex_edge=send,
        relinquish_reflex=lambda key: transfers.append((round(clock[0] * 1000), key)),
    )
    inputs = NS(
        dispatched=lambda *a: None,
        relinquish=lambda held: None,
        player=NS(shared_state=lambda: (0, frozenset(player))),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=128, height=128), controls=list(_CONTROLS))
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if writer.partner is None:
        writer.partner = CooperativePlay(inputs, _CONTROLS)

    def tick(ms: int, generation: int = 1) -> None:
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
        assert writer.stop_reason is None

    return NS(
        episode=episode, writer=writer, tick=tick, player=player,
        verify_blocked=verify_blocked, busy_on_send=busy_on_send,
        physical=physical, transfers=transfers, checks=checks, attempts=attempts,
    )


def _run_multibeat(*, key: str = 'e', gap: int = 0, kind: str = 'verify', later: str = 'same',
                   role: str = 'companion', beats: int = 2, skip_between: bool = False,
                   clear_after_first: bool = False):
    h = _make_run()
    ep, sh = h.episode, h.episode.short
    sh.publish(1, None, guard=GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60))
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)

    if role == 'companion':
        pairs = [('j', key), (key, None)]
    elif role == 'primary':
        pairs = [(key, None), ('j', key)]
    else:
        pairs = [(key, None)] * beats

    counter = MoveCounter(
        beats=[
            CounterBeat(control=primary, companion=companion, at_ms=i * (60 + gap), hold_ms=60)
            for i, (primary, companion) in enumerate(pairs)
        ],
        earliest_ms=240, latest_ms=40, authorized=True,
    )
    fc = Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True)
    ep.forecasts.append(fc)
    sh.offer_contact(
        fc, NS(number=7, counter=counter, experiment=lambda *a, **kw: 120),
        1, 1.01, h.writer.control_epoch,
    )
    ticks = [
        ms for ms in range(1150, 1150 + (60 + gap) * beats + 60, 8)
        if not (skip_between and 1210 <= ms < 1210 + gap)
    ]
    ep.frames.extend(Sample(ms, ms, 1, b'', None, None, Motion(), 0) for ms in (1000, 1010, *ticks))

    for ms in ticks:
        mode = kind if ms < 1210 + gap or later == 'same' else later
        if clear_after_first and ms > 1150:
            mode = 'clear'
        h.verify_blocked.clear()
        h.busy_on_send.clear()
        h.player.clear()
        if mode == 'verify':
            h.verify_blocked.add(key)
        elif mode == 'busy':
            h.busy_on_send.add(key)
        elif mode == 'player' or (mode == 'takeover' and ms >= 1166):
            h.player.add(key)
        h.tick(ms)

    clip = ep.clip()
    return h, clip, clip.trials[-1]


@pytest.mark.parametrize(
    ('kwargs', 'expected_rows', 'expected_counts'),
    [
        (dict(kind='verify', gap=0), [{'beat': 1, 'control': 'e', 'reason': 'occupied'}], {'occupied': 1}),
        (dict(kind='busy', gap=0), [{'beat': 1, 'control': 'e', 'reason': 'occupied'}], {'occupied': 1}),
        (dict(kind='verify', gap=1), [{'beat': 1, 'control': 'e', 'reason': 'occupied'}], {'occupied': 1}),
        (dict(kind='busy', gap=40, skip_between=True), [{'beat': 1, 'control': 'e', 'reason': 'occupied'}], {'occupied': 1}),
        (dict(key='mouse_left', kind='busy', gap=0),
         [{'beat': 1, 'control': 'mouse_left', 'reason': 'occupied'}], {'occupied': 1}),
        (dict(kind='verify', gap=0, clear_after_first=True),
         [{'beat': 1, 'control': 'e', 'reason': 'occupied'}], {'occupied': 1}),
        (dict(kind='verify', gap=0, role='same', beats=2),
         [{'beat': i, 'control': 'e', 'reason': 'occupied'} for i in range(2)], {'occupied': 2}),
        (dict(kind='verify', gap=0, role='same', beats=6),
         [{'beat': i, 'control': 'e', 'reason': 'occupied'} for i in range(6)], {'occupied': 6}),
    ],
)
def test_continuous_occupied_skip_preserves_occupied_across_role_switch_and_multibeat(
    kwargs, expected_rows, expected_counts,
):
    key = kwargs.get('key', 'e')
    h, clip, trial = _run_multibeat(**kwargs)

    assert trial['primary_yielded'] == expected_rows
    assert trial_primary_yield_counts(trial) == expected_counts
    assert trial['yielded'] == {key: 'occupied'}
    assert list(h.writer.partner.withheld) == [(1150, key, 'occupied')]
    assert dict(h.writer.partner.yields) == {key: 1}
    assert not any(ev[1] == key for ev in h.physical)
    assert len([c for c in h.checks if c[1] == key]) == 1

    _, payload, _ = timeline(clip, max_frames=18)
    assert payload['guard_coverage'].get('yielded_primary', {}) == expected_counts
    assert payload['candidate_phases'][0]['guard_outcome'].get('yielded_primary', {}) == expected_counts


def test_sampled_gap_clears_skip_reason_allowing_new_reason_or_clean_press():
    # 1) occupied -> sampled gap -> player_overlap
    h1, _, t1 = _run_multibeat(kind='verify', later='player', gap=20)
    assert t1['yielded'] == {'e': 'occupied'}
    assert t1['primary_yielded'] == [{'beat': 1, 'control': 'e', 'reason': 'player_overlap'}]
    assert list(h1.writer.partner.withheld) == [(1150, 'e', 'occupied'), (1230, 'e', 'player_overlap')]

    # 2) player_overlap -> sampled gap -> occupied
    h2, _, t2 = _run_multibeat(kind='player', later='busy', gap=20)
    assert t2['yielded'] == {'e': 'player_overlap'}
    assert t2['primary_yielded'] == [{'beat': 1, 'control': 'e', 'reason': 'occupied'}]
    assert list(h2.writer.partner.withheld) == [(1150, 'e', 'player_overlap'), (1230, 'e', 'occupied')]

    # 3) occupied -> sampled gap -> clear dispatches beat 1 normally
    h3, _, t3 = _run_multibeat(kind='verify', later='clear', gap=20)
    assert t3['primary_yielded'] == []
    assert any(k == 'e' and down for _, k, down in h3.physical)


def test_real_transfer_takes_priority_over_overlap_and_next_beat_records_overlap():
    h, _, trial = _run_multibeat(kind='takeover', role='same', gap=20)
    assert h.transfers == [(1166, 'e')]
    assert h.physical == [(1150, 'e', True)]
    assert trial['yielded'] == {'e': 'transferred_to_player'}
    assert trial['primary_yielded'] == [
        {'beat': 0, 'control': 'e', 'reason': 'transferred_to_player'},
        {'beat': 1, 'control': 'e', 'reason': 'player_overlap'},
    ]


def test_generation_switch_clears_active_skip_reason_without_gap():
    h = _make_run()
    h.verify_blocked.add('e')
    h.writer.pending = (1, Drive(view='pan', keys=['e']))
    h.tick(1000, generation=1)
    assert h.writer.partner.skip_reason('e') == 'occupied'
    assert h.physical == []

    # Generation 2 requests 'e' immediately with no gap tick; stale 'occupied' must be cleared.
    h.verify_blocked.clear()
    h.player.add('e')
    h.writer.pending = (2, Drive(view='pan', keys=['e']))
    ev = dict(frame=1008, presses={})
    chunk = ActionChunk(steps=[ChunkAction(control='e', at_ms=0, duration_ms=80)])
    assert h.writer.chunks.trigger_reflex(chunk, 'confirmed_loss', 1.008, cooldown_ms=0, event=ev)
    h.tick(1008, generation=2)
    assert h.writer.partner.skip_reason('e') == 'player_overlap'
    assert ev['yielded'] == {'e': 'player_overlap'}

    # Generation 3 requests 'e' cleanly with player clear -> dispatches immediately.
    h.player.clear()
    h.writer.chunks.clear()
    h.writer.pending = (3, Drive(view='pan', keys=['e']))
    h.tick(1016, generation=3)
    assert h.writer.partner.skip_reason('e') is None
    assert h.physical == [(1016, 'e', True)]


def test_opposing_direction_conflict_keeps_withheld_conflicting_and_trial_player_overlap():
    h = _make_run()
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000, generation=1)
    h.player.add('a')
    ev = dict(frame=1008, presses={})
    chunk = ActionChunk(steps=[ChunkAction(control='d', at_ms=0, duration_ms=100)])
    assert h.writer.chunks.trigger_reflex(chunk, 'confirmed_loss', 1.008, cooldown_ms=0, event=ev)
    h.tick(1008, generation=1)
    assert h.physical == []
    assert list(h.writer.partner.withheld) == [(1008, 'd', 'conflicting_control')]
    assert h.writer.partner.skip_reason('d') == 'conflicting_control'
    assert ev['yielded'] == {'d': 'player_overlap'}
