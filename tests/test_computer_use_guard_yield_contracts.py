"""Portable contract regressions for timed_guard primary yield ambiguity and contradictions."""
from __future__ import annotations

from copy import deepcopy

import pytest

from src.computer_use.fast_actor.learning import guard_evidence
from src.computer_use.fast_actor.learning.recording_types import Clip, Sample
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.realtime import horizon_contracts
from src.computer_use.realtime.horizon_contracts import trial_primary_yield_counts
from src.computer_use.realtime.move_clock import Forecast
from src.computer_use.realtime.trajectory import Motion


def test_canonical_yield_helper_shared_legacy_and_malformed_guards():
    assert guard_evidence.trial_primary_yield_counts is horizon_contracts.trial_primary_yield_counts
    assert guard_evidence.trial_primary_controls is horizon_contracts.trial_primary_controls

    # Legacy events without primary_yielded use chosen primary controls and never fabricate when control is absent.
    assert trial_primary_yield_counts(dict(control='j', yielded={'j': 'occupied', 'q': 'player_overlap'})) == {
        'occupied': 1,
    }
    assert trial_primary_yield_counts(
        dict(control='k', companion='e', used_fallback=True, guard_controls=['e', 'j'], yielded={'e': 'occupied'}),
    ) == {}
    assert trial_primary_yield_counts(dict(yielded={'j': 'occupied'})) == {}

    # Recorded empty or non-list primary_yielded never falls back to raw yielded.
    assert trial_primary_yield_counts(
        dict(control='j', guard_controls=['e', 'j'], yielded={'e': 'occupied'}, primary_yielded=[]),
    ) == {}
    assert trial_primary_yield_counts(
        dict(control='j', yielded={'j': 'occupied'}, primary_yielded=None),
    ) == {}

    # Malformed rows and duplicate beat entries are safely rejected / deduplicated.
    malformed = [
        'bad',
        {'beat': True, 'control': 'j', 'reason': 'occupied'},
        {'beat': -1, 'control': 'j', 'reason': 'occupied'},
        {'beat': 0, 'control': 'q', 'reason': 'occupied'},
        {'beat': 0, 'control': 'j', 'reason': ''},
        {'beat': 1, 'control': 'e', 'reason': 'player_overlap'},
        {'beat': 1, 'control': 'e', 'reason': 'occupied'},
    ]
    assert trial_primary_yield_counts(
        dict(control='j', guard_controls=['e', 'j'], primary_yielded=malformed),
    ) == {'player_overlap': 1}


@pytest.mark.parametrize(
    ('event', 'expected'),
    [
        # Legacy shared-companion ambiguity excluded; independent primary / single / distinct multi / fallback kept.
        (dict(control='j', companion='e', beats=2, guard_controls=['e', 'j'], yielded={'e': 'player_overlap'}), {}),
        (dict(control='j', companion='e', beats=2, guard_controls=['e', 'j'],
              yielded={'e': 'player_overlap', 'j': 'occupied'}), {'occupied': 1}),
        (dict(control='j', companion='q', yielded={'j': 'occupied'}), {'occupied': 1}),
        (dict(control='j', companion='q', beats=2, guard_controls=['e', 'j'], yielded={'e': 'occupied'}),
         {'occupied': 1}),
        (dict(control='k', companion='e', used_fallback=True, beats=2, guard_controls=['e', 'j'],
              yielded={'k': 'occupied'}), {'occupied': 1}),
        (dict(control='k', companion='e', used_fallback=True, beats=2, guard_controls=['e', 'j'],
              yielded={'e': 'player_overlap'}), {}),
        # Explicit beat-0 wrong control, out-of-bounds beat, single-beat beat>=1, and fallback beat>=1 rejected.
        (dict(control='j', companion='e', beats=2, guard_controls=['e', 'j'], yielded={'e': 'player_overlap'},
              primary_yielded=[{'beat': 0, 'control': 'e', 'reason': 'player_overlap'}]), {}),
        (dict(control='j', companion='q', beats=2, guard_controls=['e', 'j'], yielded={'e': 'occupied'},
              primary_yielded=[{'beat': 2, 'control': 'e', 'reason': 'occupied'}]), {}),
        (dict(control='j', companion='q', yielded={'j': 'occupied'},
              primary_yielded=[{'beat': 1, 'control': 'j', 'reason': 'occupied'}]), {}),
        (dict(control='k', companion='e', used_fallback=True, beats=2, guard_controls=['e', 'j'],
              yielded={'k': 'occupied'}, primary_yielded=[{'beat': 1, 'control': 'k', 'reason': 'occupied'}]), {}),
        (dict(control='k', companion='e', used_fallback=True, beats=2, guard_controls=['e', 'j'],
              yielded={'k': 'occupied'}, primary_yielded=[{'beat': 0, 'control': 'k', 'reason': 'occupied'}]),
         {'occupied': 1}),
        # Contradictory rows are rejected before beat dedupe so valid rows remain intact.
        (dict(control='j', companion='e', beats=2, guard_controls=['e', 'j'],
              yielded={'e': 'player_overlap', 'j': 'occupied'},
              primary_yielded=[{'beat': 2, 'control': 'j', 'reason': 'occupied'},
                               {'beat': 1, 'control': 'e', 'reason': 'player_overlap'}]), {'player_overlap': 1}),
        (dict(control='j', companion='e', beats=2, guard_controls=['e', 'j'],
              yielded={'e': 'player_overlap', 'j': 'occupied'},
              primary_yielded=[{'beat': 0, 'control': 'e', 'reason': 'player_overlap'},
                               {'beat': 0, 'control': 'j', 'reason': 'occupied'}]), {'occupied': 1}),
        # Per-beat primary reason may differ from raw companion first-yield reason.
        (dict(control='j', companion='e', beats=2, guard_controls=['e', 'j'], yielded={'e': 'occupied'},
              primary_yielded=[{'beat': 1, 'control': 'e', 'reason': 'player_overlap'}]), {'player_overlap': 1}),
        # Duplicate valid beat counts once.
        (dict(control='j', companion='q', beats=2, guard_controls=['e', 'j'], yielded={'e': 'occupied'},
              primary_yielded=[{'beat': 1, 'control': 'e', 'reason': 'occupied'},
                               {'beat': 1, 'control': 'e', 'reason': 'occupied'}]), {'occupied': 1}),
        # Contract 6-beat cap (MoveCounter.beats max_length=6): beat=6 rejected with omitted beats or beats=7;
        # beat=5 allowed when uncapped or beats=6; smaller declared beats still enforced.
        (dict(control='j', guard_controls=['j', 'e'], yielded={'e': 'occupied', 'j': 'player_overlap'},
              primary_yielded=[{'beat': 6, 'control': 'e', 'reason': 'occupied'},
                               {'beat': 0, 'control': 'j', 'reason': 'player_overlap'}]), {'player_overlap': 1}),
        (dict(control='j', beats=7, guard_controls=['j', 'e'], yielded={'e': 'occupied', 'j': 'player_overlap'},
              primary_yielded=[{'beat': 6, 'control': 'e', 'reason': 'occupied'},
                               {'beat': 0, 'control': 'j', 'reason': 'player_overlap'}]), {'player_overlap': 1}),
        (dict(control='j', guard_controls=['j', 'e'], yielded={'e': 'occupied'},
              primary_yielded=[{'beat': 5, 'control': 'e', 'reason': 'occupied'}]), {'occupied': 1}),
        (dict(control='j', beats=6, guard_controls=['j', 'e'], yielded={'e': 'occupied'},
              primary_yielded=[{'beat': 5, 'control': 'e', 'reason': 'occupied'}]), {'occupied': 1}),
        (dict(control='j', beats=4, guard_controls=['j', 'e'], yielded={'e': 'occupied'},
              primary_yielded=[{'beat': 4, 'control': 'e', 'reason': 'occupied'}]), {}),
        # Explicit single-beat legacy record (beats=1) only allows beat-0 control even with stale guard_controls.
        (dict(control='j', beats=1, guard_controls=['j', 'e'],
              yielded={'e': 'occupied', 'j': 'player_overlap'}), {'player_overlap': 1}),
        (dict(control='j', beats=1, guard_controls=['j', 'e'], yielded={'e': 'occupied'}), {}),
        # Legacy records with more distinct primary keys than valid beats can only attribute beat-0 control.
        (dict(control='j', beats=2, guard_controls=['e', 'j', 'k'],
              yielded={'j': 'player_overlap', 'e': 'occupied', 'k': 'occupied'}), {'player_overlap': 1}),
        (dict(control='j', beats=2, guard_controls=['k', 'j', 'e'],
              yielded={'k': 'transferred_to_player', 'j': 'player_overlap', 'e': 'occupied'}), {'player_overlap': 1}),
        (dict(control='j', beats=2, guard_controls=['e', 'j', 'k'],
              yielded={'k': 'transferred_to_player', 'e': 'occupied'}), {}),
        (dict(control='j', beats=6, guard_controls=list('ejkluio'),
              yielded={k: ('player_overlap' if k == 'j' else 'occupied') for k in 'jekluio'}), {'player_overlap': 1}),
        (dict(control='j', beats=7, guard_controls=list('ejkluio'),
              yielded={k: ('player_overlap' if k == 'j' else 'occupied') for k in 'jekluio'}), {'player_overlap': 1}),
        (dict(control='j', guard_controls=list('ejkluio'),
              yielded={k: ('player_overlap' if k == 'j' else 'occupied') for k in 'jekluio'}), {'player_overlap': 1}),
        # Valid multi-beat legacy records (including duplicate entries in guard_controls and up to 6 distinct keys) stay intact.
        (dict(control='j', beats=2, guard_controls=list('jeej'),
              yielded={'e': 'occupied', 'j': 'player_overlap'}), {'occupied': 1, 'player_overlap': 1}),
        (dict(control='j', beats=6, guard_controls=list('ejklui'),
              yielded={k: ('player_overlap' if k == 'j' else 'occupied') for k in 'jeklui'}),
         {'player_overlap': 1, 'occupied': 5}),
    ],
)
def test_yield_ambiguity_and_contradiction_alignment_across_review_modes(event, expected):
    row = dict(reason='timed_guard', frame=1010, move=7, policy=1, predicted_ms=1260, state='finished', **event)
    snapshot = deepcopy(row)
    assert trial_primary_yield_counts(row) == expected
    assert row == snapshot

    samples = tuple(Sample(n, n, 1, b'', None, None, Motion(), 0) for n in (1000, 1010, 1150, 1260, 1410))
    clip = Clip(samples, (), (), (row,), forecasts=(Forecast(7, 1010, 1010, 1260, 0.9, 1.0, True),))
    for cap in (None, 18, 10, 14):
        _, payload, _ = timeline(clip if cap != 14 else clip.after(1000), max_frames=cap)
        assert payload['guard_coverage'].get('yielded_primary', {}) == expected
        out = payload['candidate_phases'][0]['guard_outcome']
        assert out.get('yielded') == event['yielded']
        assert out.get('yielded_primary', {}) == expected
