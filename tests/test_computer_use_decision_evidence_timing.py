"""Targeted portable tests for same-clock decision_evidence timing boundaries."""
from __future__ import annotations

import copy
import json

from src.computer_use.fast_actor.learning.decision_timing import TIMING_BASIS
from src.computer_use.fast_actor.learning.handoff_summary import summarize_learning
from src.computer_use.fast_actor.learning.receipt import decisions_with_evidence


def _selection(
    decision: int,
    *,
    frame: int | None = None,
    policy: int | None = 1,
    observed_ms: int | None = 1000,
    activated_ms: int | None = 1100,
    first_edge_ms: int | None = 1120,
    inherited: list[str] | tuple[str, ...] = (),
    observed_controls: list[str] | None = None,
    presses: dict[str, int] | None = None,
    actor_frame_ms: int | None = None,
    player_frame_ms: int | None = None,
    lesson: int | None = None,
    adopted: bool | None = None,
    advice_source: int | None = None,
    summary: str = 'tactic',
    subsequent_effect: str | None = None,
    subsequent_evidence: str | None = None,
    subsequent_credited: bool | None = None,
    player_assisted_after: bool | None = None,
    delayed_result: dict | None = None,
) -> dict:
    dispatch = None
    if policy is not None:
        dispatch = dict(
            observed_ms=observed_ms,
            activated_ms=activated_ms,
            inherited=list(inherited),
            pointer_events=0,
            withheld={},
            transferred={},
        )
        if presses is not None:
            dispatch['presses'] = dict(presses)
    row: dict = dict(
        decision=decision,
        frame=frame if frame is not None else decision * 100,
        policy=policy,
        summary=summary,
        lesson=lesson,
        adopted=adopted,
        advice_source=advice_source,
        observed_controls=list(observed_controls or []),
        first_edge_ms=first_edge_ms,
        dispatch=dispatch,
        subsequent_effect=subsequent_effect,
        subsequent_evidence=subsequent_evidence,
        subsequent_credited=subsequent_credited,
        player_assisted_after=player_assisted_after,
        delayed_result=delayed_result,
    )
    if actor_frame_ms is not None:
        row['actor_actions_before'] = dict(
            source='agent',
            from_ms=max(0, actor_frame_ms - 500),
            through_ms=actor_frame_ms,
            frame_ms=actor_frame_ms,
            incomplete=False,
            omitted=0,
            actions=[],
        )
    if player_frame_ms is not None:
        row['player_actions_before'] = dict(
            source='player',
            from_ms=max(0, player_frame_ms - 500),
            through_ms=player_frame_ms,
            frame_ms=player_frame_ms,
            incomplete=False,
            omitted=0,
            actions=[],
        )
    return row


def test_r165_and_r184_activated_after_capture_prevents_pre_activation_attribution():
    # Mirrors R165 decision 30 (P19) and R184 decision 52 (P43): next frame captured before activation.
    r165_selections = [
        _selection(
            30, frame=3654, policy=19, observed_ms=68277, activated_ms=69811, first_edge_ms=69838,
            inherited=[], observed_controls=['ctrl', 'd', 'mouse_left', 'r'],
            presses={'d': 1, 'r': 1, 'ctrl': 1, 'mouse_left': 4},
            adopted=True, advice_source=29, summary='retreat and heal',
            subsequent_effect='unchanged', subsequent_evidence='still obstructed by pillar',
            subsequent_credited=False, player_assisted_after=False,
        ),
        _selection(
            31, frame=3740, policy=20, observed_ms=69810, activated_ms=71857, first_edge_ms=71863,
            actor_frame_ms=69810,
        ),
    ]
    ev = decisions_with_evidence(r165_selections)
    item = ev['live_advice'][0]
    assert item['decision'] == 30
    assert item['adopted'] is True and item['advice_source'] == 29
    assert item['subsequent_effect'] == 'unchanged'
    assert item['subsequent_evidence'] == 'still obstructed by pillar'
    assert item['subsequent_credited'] is False
    assert item['player_assisted_after'] is False
    assert 'observed_controls' not in item
    assert item['subsequent_timing'] == {
        'relation': 'activated_after_capture',
        'active_before_capture': False,
        'new_input_before_capture': False,
        'next_decision': 31,
        'next_frame_ms': 69810,
        'activated_ms': 69811,
        'first_edge_ms': 69838,
        'basis': TIMING_BASIS,
    }
    assert 'inherited_controls' not in item['subsequent_timing']

    # R184 decision 52 (P43), plus inherited keys present on late activation must not be claimed pre-capture.
    r184_selections = [
        _selection(
            52, frame=6813, policy=43, observed_ms=122299, activated_ms=125740, first_edge_ms=125759,
            inherited=['w'], observed_controls=['d'], presses={'d': 1},
            adopted=True, advice_source=51, summary='strafe right onto stairs',
            subsequent_effect='unchanged', subsequent_evidence='only prior w continuation occurred',
            subsequent_credited=False, player_assisted_after=False,
        ),
        _selection(
            53, frame=7006, policy=44, observed_ms=125731, activated_ms=128610, first_edge_ms=128620,
            actor_frame_ms=125731,
        ),
    ]
    item_184 = decisions_with_evidence(r184_selections)['live_advice'][0]
    assert item_184['subsequent_timing']['relation'] == 'activated_after_capture'
    assert item_184['subsequent_timing']['active_before_capture'] is False
    assert item_184['subsequent_timing']['new_input_before_capture'] is False
    assert item_184['subsequent_timing']['next_frame_ms'] == 125731
    assert 'inherited_controls' not in item_184['subsequent_timing']


def test_r164_counterexample_preserves_credited_progress_player_and_inherited_controls():
    # Mirrors R164 decision 8: real credited crossed, active before capture with inherited 'w' and player assist,
    # while first new input edge occurred after frame 1108.
    selections = [
        _selection(
            8, frame=895, policy=6, observed_ms=18382, activated_ms=20393, first_edge_ms=22976,
            inherited=['w'], observed_controls=['w'], presses={'w': 1},
            adopted=True, advice_source=7, summary='ascend wide stone stairs',
            subsequent_effect='crossed', subsequent_evidence='climbed several steps toward courtyard',
            subsequent_credited=True, player_assisted_after=True,
        ),
        _selection(
            9, frame=1108, policy=7, observed_ms=22807, activated_ms=24983, first_edge_ms=27549,
            inherited=['w'], observed_controls=['w'], presses={'w': 1},
            actor_frame_ms=22807, player_frame_ms=22807,
            lesson=163, adopted=True, advice_source=8,
            subsequent_effect='crossed', subsequent_evidence='reached upper landing',
            subsequent_credited=False, player_assisted_after=True,
        ),
        _selection(
            10, frame=1333, policy=8, observed_ms=27479, activated_ms=28100, first_edge_ms=28200,
            actor_frame_ms=27479, player_frame_ms=27479,
        ),
    ]
    ev = decisions_with_evidence(selections)
    d8 = ev['live_advice'][0]
    assert d8['decision'] == 8
    assert d8['subsequent_effect'] == 'crossed'
    assert d8['subsequent_credited'] is True
    assert d8['player_assisted_after'] is True
    assert d8['subsequent_timing'] == {
        'relation': 'activated_before_new_input_after',
        'active_before_capture': True,
        'new_input_before_capture': False,
        'next_decision': 9,
        'next_frame_ms': 22807,
        'activated_ms': 20393,
        'first_edge_ms': 22976,
        'inherited_controls': ['w'],
        'basis': TIMING_BASIS,
    }
    d9 = ev['prior_reviews'][0]
    assert d9['decision'] == 9
    assert d9['subsequent_timing']['relation'] == 'activated_before_new_input_after'
    assert d9['subsequent_timing']['inherited_controls'] == ['w']


def test_normal_preceding_input_uses_same_clock_and_marks_non_causal_basis():
    selections = [
        _selection(
            4, frame=400, policy=3, observed_ms=5000, activated_ms=5400, first_edge_ms=5430,
            inherited=['w'], observed_controls=['d'], presses={'d': 1},
            lesson=12, subsequent_effect='crossed', subsequent_evidence='entered archway',
            subsequent_credited=True, player_assisted_after=False,
        ),
        # Next decision has policy=None (e.g. passive/stop turn), so cutoff comes from actor_actions_before.frame_ms.
        _selection(
            5, frame=520, policy=None, first_edge_ms=None, actor_frame_ms=7100,
        ),
    ]
    item = decisions_with_evidence(selections)['prior_reviews'][0]
    assert item['subsequent_timing'] == {
        'relation': 'first_input_before_capture',
        'active_before_capture': True,
        'new_input_before_capture': True,
        'next_decision': 5,
        'next_frame_ms': 7100,
        'activated_ms': 5400,
        'first_edge_ms': 5430,
        'inherited_controls': ['w'],
        'basis': TIMING_BASIS,
    }


def test_no_new_input_and_never_activated_are_distinguished():
    selections = [
        _selection(
            20, frame=2000, policy=15, observed_ms=38000, activated_ms=39918, first_edge_ms=None,
            inherited=['w', 'a'], adopted=True, advice_source=19,
            subsequent_effect='crossed', subsequent_evidence='continued climbing',
            subsequent_credited=True, player_assisted_after=False,
        ),
        _selection(
            21, frame=2100, policy=16, observed_ms=41333, activated_ms=None, first_edge_ms=None,
            inherited=[], lesson=77,
            subsequent_effect='unchanged', subsequent_evidence='cancelled before activation',
            subsequent_credited=False, player_assisted_after=False,
        ),
        _selection(22, frame=2200, policy=17, observed_ms=43000, activated_ms=43100, first_edge_ms=43120),
    ]
    ev = decisions_with_evidence(selections)
    no_new = ev['live_advice'][0]
    assert no_new['subsequent_timing'] == {
        'relation': 'activated_no_new_input',
        'active_before_capture': True,
        'new_input_before_capture': False,
        'next_decision': 21,
        'next_frame_ms': 41333,
        'activated_ms': 39918,
        'first_edge_ms': None,
        'inherited_controls': ['a', 'w'],
        'basis': TIMING_BASIS,
    }
    never_active = ev['prior_reviews'][0]
    assert never_active['subsequent_timing'] == {
        'relation': 'not_activated',
        'active_before_capture': False,
        'new_input_before_capture': False,
        'next_decision': 22,
        'next_frame_ms': 43000,
        'activated_ms': None,
        'first_edge_ms': None,
        'basis': TIMING_BASIS,
    }


def test_same_millisecond_boundaries_remain_uncertain():
    selections = [
        # Case A: activated before capture, first_edge_ms == next_frame_ms (mirrors R170 d17)
        _selection(
            17, frame=1700, policy=10, observed_ms=21000, activated_ms=22877, first_edge_ms=22887,
            inherited=['w'], adopted=True, advice_source=16,
            subsequent_effect='unchanged', subsequent_evidence='same ms first edge',
            subsequent_credited=False, player_assisted_after=False,
        ),
        # Case B: activated_ms == next_frame_ms, first_edge_ms strictly after capture
        _selection(
            18, frame=1800, policy=11, observed_ms=22887, activated_ms=24000, first_edge_ms=24020,
            inherited=['w'], lesson=50,
            subsequent_effect='unchanged', subsequent_evidence='same ms activation',
            subsequent_credited=False, player_assisted_after=False,
        ),
        _selection(19, frame=1900, policy=12, observed_ms=24000, activated_ms=24500, first_edge_ms=24510),
    ]
    ev = decisions_with_evidence(selections)
    same_edge = ev['live_advice'][0]['subsequent_timing']
    assert same_edge == {
        'relation': 'same_ms_uncertain',
        'active_before_capture': True,
        'new_input_before_capture': None,
        'next_decision': 18,
        'next_frame_ms': 22887,
        'activated_ms': 22877,
        'first_edge_ms': 22887,
        'inherited_controls': ['w'],
        'basis': TIMING_BASIS,
    }
    same_act = ev['prior_reviews'][0]['subsequent_timing']
    assert same_act == {
        'relation': 'same_ms_uncertain',
        'active_before_capture': None,
        'new_input_before_capture': False,
        'next_decision': 19,
        'next_frame_ms': 24000,
        'activated_ms': 24000,
        'first_edge_ms': 24020,
        'basis': TIMING_BASIS,
    }
    assert 'inherited_controls' not in same_act


def test_missing_next_non_contiguous_conflicting_and_delayed_results_never_misassociate():
    # Non-contiguous decisions (37 followed by 39, skipping 38): must NOT pair 37 with 39.
    # Also carries delayed_result for 39, which must NOT be treated as the 37->38 cutoff.
    non_contiguous = [
        _selection(
            37, frame=4677, policy=27, observed_ms=83647, activated_ms=85153, first_edge_ms=87696,
            inherited=['mouse_right'], adopted=True, advice_source=36,
            subsequent_effect='verified_action', subsequent_evidence='stepped back',
            subsequent_credited=False, player_assisted_after=False,
            delayed_result={'after': 39, 'effect': 'view_only', 'evidence': 'later', 'credited': False},
        ),
        _selection(39, frame=4890, policy=28, observed_ms=87430, activated_ms=88000, first_edge_ms=88050),
    ]
    ev_gap = decisions_with_evidence(non_contiguous)['live_advice'][0]
    assert ev_gap['subsequent_timing'] == {
        'relation': 'insufficient_timing',
        'reason': 'missing_next_decision',
        'active_before_capture': None,
        'new_input_before_capture': None,
        'activated_ms': 85153,
        'first_edge_ms': 87696,
        'basis': TIMING_BASIS,
    }

    # Delayed result ONLY (no immediate subsequent_* fields): must NOT attach subsequent_timing.
    delayed_only = [
        _selection(
            10, frame=1000, policy=8, observed_ms=10000, activated_ms=10200, first_edge_ms=10250,
            adopted=True, advice_source=9,
            subsequent_effect=None, subsequent_evidence=None, subsequent_credited=None,
            delayed_result={'after': 12, 'effect': 'verified_action', 'evidence': 'open', 'credited': True},
        ),
        _selection(11, frame=1100, policy=9, observed_ms=11000, activated_ms=11200, first_edge_ms=11250),
        _selection(12, frame=1200, policy=10, observed_ms=12000, activated_ms=12200, first_edge_ms=12250),
    ]
    ev_delayed = decisions_with_evidence(delayed_only)['live_advice'][0]
    assert 'subsequent_timing' not in ev_delayed
    assert 'delayed_result' not in ev_delayed

    # Conflicting next-capture clocks and inconsistent dispatch timing both yield insufficient_timing.
    conflicting = [
        _selection(
            1, frame=100, policy=1, observed_ms=1000, activated_ms=1100, first_edge_ms=1120,
            lesson=3, subsequent_effect='unchanged', subsequent_evidence='same', subsequent_credited=False,
        ),
        _selection(2, frame=200, policy=2, observed_ms=2000, actor_frame_ms=2050),
    ]
    assert decisions_with_evidence(conflicting)['prior_reviews'][0]['subsequent_timing']['reason'] == 'conflicting_next_capture_ms'

    inconsistent = [
        _selection(
            1, frame=100, policy=1, observed_ms=1000, activated_ms=1100, first_edge_ms=None,
            observed_controls=['w'], presses={'w': 1},
            lesson=3, subsequent_effect='unchanged', subsequent_evidence='same', subsequent_credited=False,
        ),
        _selection(2, frame=200, policy=2, observed_ms=2000),
    ]
    assert decisions_with_evidence(inconsistent)['prior_reviews'][0]['subsequent_timing']['reason'] == 'inconsistent_dispatch_timing'

    passive = [
        _selection(
            8, frame=800, policy=None, first_edge_ms=None,
            lesson=4, subsequent_effect='unchanged', subsequent_evidence='maintained', subsequent_credited=False,
        ),
        _selection(9, frame=900, policy=5, observed_ms=9000),
    ]
    passive_timing = decisions_with_evidence(passive)['prior_reviews'][0]['subsequent_timing']
    assert passive_timing['relation'] == 'insufficient_timing'
    assert passive_timing['reason'] == 'no_policy_dispatch'
    assert passive_timing['next_decision'] == 9 and passive_timing['next_frame_ms'] == 9000


def test_summarize_learning_keeps_timing_compact_and_does_not_bloat_unselected_history():
    earlier_selections = [
        _selection(
            i, frame=i * 100, policy=i, observed_ms=i * 1000, activated_ms=i * 1000 + 50,
            first_edge_ms=i * 1000 + 80, adopted=(i % 5 == 0), lesson=(10 if i % 7 == 0 else None),
            subsequent_effect='unchanged', subsequent_evidence='obs', subsequent_credited=False,
        )
        for i in range(1, 41)
    ]
    latest_selections = [
        _selection(
            i, frame=i * 100, policy=i, observed_ms=i * 1000,
            activated_ms=(i + 1) * 1000 + 5 if i == 30 else i * 1000 + 50,
            first_edge_ms=(i + 1) * 1000 + 25 if i == 30 else i * 1000 + 80,
            adopted=(i == 30), advice_source=(29 if i == 30 else None),
            lesson=(99 if i == 10 else None),
            subsequent_effect='unchanged', subsequent_evidence='obs', subsequent_credited=(i == 10),
            player_assisted_after=False,
        )
        for i in range(1, 51)
    ]
    learning = dict(
        stop='blocked', elapsed_ms=100000, steps=90, decisions=90,
        rounds=[
            dict(round=1, status='blocked', selections=earlier_selections, bindings={'updates': []}),
            dict(round=2, status='blocked', selections=latest_selections, bindings={'updates': []}),
        ],
    )
    snapshot = copy.deepcopy(learning)
    summary = summarize_learning(learning, decision_evidence_fn=decisions_with_evidence)
    assert learning == snapshot
    assert 'decision_evidence' not in summary['rounds'][0]
    ev = summary['rounds'][1]['decision_evidence']
    assert len(ev['prior_reviews']) == 1 and len(ev['live_advice']) == 1
    assert ev['prior_reviews'][0]['subsequent_timing']['relation'] == 'first_input_before_capture'
    assert ev['live_advice'][0]['subsequent_timing']['relation'] == 'activated_after_capture'
    assert summary['rounds'][1]['actor'] == {
        'lesson_uses': 1, 'adopted': 1, 'armed_loss': 0, 'player_assisted': 0,
    }
    assert len(json.dumps(ev, ensure_ascii=False)) < 1200
