"""Portable regressions for beat-2-only primary_yielded publication and nested-dict caller isolation."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording_types import Sample
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_edge_ownership import _make_harness


def _setup_two_beat_trial(first_key: str, second_key: str, *, companion: str | None = None):
    h = _make_harness(with_partner=True)
    ep = h.episode
    ep._writer = h.writer
    ep.short.publish(1, None, guard=GuardPlan(control='j', hold_ms=120, earliest_ms=240, latest_ms=60))
    h.writer.pending = (1, Drive(view='pan', keys=[]))
    h.tick(1000)
    for ms in (1000, 1010, 1150, 1230, 1260):
        ep.frames.append(Sample(ms, ms, 1, b'', None, None, Motion(), 0))
    beats = [
        CounterBeat(control=first_key, companion=companion, hold_ms=60),
        CounterBeat(control=second_key, at_ms=100, hold_ms=60),
    ]
    counter = MoveCounter(beats=beats, earliest_ms=240, latest_ms=40, authorized=True)
    fc = Forecast(7, 1010, 1010, 1230, 0.9, 1.0, True)
    ep.forecasts.append(fc)
    ep.short.offer_contact(
        fc, NS(number=7, experiment=lambda *a, **kw: 90, counter=counter),
        1, 1.01, h.writer.control_epoch,
    )
    return h


@pytest.mark.parametrize('second_blocked', [True, False])
def test_beat_two_only_primary_yield_publishes_immediately_while_keeping_beat_one_frozen(second_blocked):
    # Beat 0: primary j succeeds, companion e is busy -> yielded={'e': 'occupied'}, primary_yielded=[].
    # Beat 1 (1260ms): when second_blocked=True, player holds e so yielded['e'] stays 'occupied',
    # state stays 'active', presses stays {'j': 1}, and the ONLY change is primary_yielded beat 1.
    h = _setup_two_beat_trial('j', 'e', companion='e')
    ep = h.episode
    h.busy_keys.add('e')
    h.tick(1150)
    h.tick(1230)

    clip_1230 = ep.clip(through_frame=1230)
    sealed_1230 = deepcopy(clip_1230.trials[0])
    assert sealed_1230['state'] == 'active'
    assert sealed_1230['presses'] == {'j': 1}
    assert sealed_1230['primary_presses'] == {'j': 1}
    assert sealed_1230['yielded'] == {'e': 'occupied'}
    assert sealed_1230['primary_yielded'] == []

    h.busy_keys.clear()
    if second_blocked:
        h.player.add('e')
    h.tick(1260)

    clip_1260 = ep.clip(through_frame=1260)
    partial_1260 = clip_1260.trials[0]
    live = ep.short.history[-1]
    _, local_rep, _ = timeline(clip_1260, max_frames=14)
    _, full_rep, _ = timeline(ep.clip(), max_frames=14)

    # Prior 1230ms clip (both retained object and fresh re-read) stays completely frozen.
    assert clip_1230.trials[0] == sealed_1230
    assert ep.clip(through_frame=1230).trials[0] == sealed_1230

    if second_blocked:
        # Yielded key map, presses, and state did not change, yet beat-1 primary_yielded is published immediately.
        assert partial_1260['state'] == 'active'
        assert partial_1260['presses'] == {'j': 1}
        assert partial_1260['yielded'] == {'e': 'occupied'}
        assert partial_1260['primary_yielded'] == [{'beat': 1, 'control': 'e', 'reason': 'player_overlap'}]
        assert partial_1260['primary_yielded'] == live['primary_yielded']
        assert local_rep['guard_coverage'].get('yielded_primary') == {'player_overlap': 1}
        assert full_rep['guard_coverage'].get('yielded_primary') == {'player_overlap': 1}
    else:
        assert partial_1260['primary_presses'] == {'j': 1, 'e': 1}
        assert partial_1260['primary_beats'] == [0, 1]
        assert partial_1260['primary_yielded'] == []
        assert local_rep['guard_coverage'].get('yielded_primary') is None
        assert full_rep['guard_coverage'].get('yielded_primary') is None


def test_caller_mutating_primary_yielded_dict_in_bounded_clip_never_pollutes_live_or_reread():
    h = _setup_two_beat_trial('e', 'k')
    h.player.add('k')
    for ms in (1150, 1230, 1260):
        h.tick(ms)

    ep = h.episode
    live_before = deepcopy(ep.short.history[-1])
    bounded = ep.clip(through_frame=1260).trials[0]
    original = deepcopy(bounded)
    assert bounded['primary_yielded'] == [{'beat': 1, 'control': 'k', 'reason': 'player_overlap'}]

    bounded['primary_presses']['e'] = 8
    bounded['primary_beats'].append(5)
    bounded['primary_yielded'][0]['reason'] = 'modified'
    bounded['yielded']['k'] = 'modified'
    bounded['presses']['e'] = 8
    bounded['guard_controls'].append('q')
    bounded['state'] = 'cancelled'

    assert ep.short.history[-1] == live_before
    assert ep.clip(through_frame=1260).trials[0] == original
    assert ep.clip().trials[0] == live_before
