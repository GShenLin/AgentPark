"""Pure synthetic regressions ensuring per-contact false-alarm explanations never leak across blocked or tied contacts."""
from __future__ import annotations

from dataclasses import replace
from itertools import permutations
from threading import Event

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.incident_review import analyze
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording_types import Clip
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.review import review_episode
from src.computer_use.fast_actor.learning.strike_conflicts import strike_false_alarm_conflicts
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.move_clock import Forecast, Strike
from tests.test_computer_use_strike_false_alarm_conflict import (
    _assessment_json,
    _incident_json,
    _make_clip,
    _seed_move,
    _strike_dict,
)

_FIRST = Forecast(83, 10, 1300, 1540, 0.82, 1.0, False, 'first:motion:1:2')
_ALARM = Forecast(83, 23, 1690, 1750, 0.79, 1.0, False, 'second:motion:1:2')
_ALT = replace(_ALARM, frame=21, ms=1630, source='third:motion:1:2')
_SAMPLED = _make_clip([(i, 1000 + 30 * i, 1) for i in range(1, 34)], forecasts=(_FIRST, _ALARM))


def _note(windup: int, contact: int, outcome: str, move: int = 83) -> Strike:
    return Strike.model_validate(_strike_dict(move, windup, contact, outcome=outcome))


def _conflicts(clip: Clip, notes: tuple[Strike, ...] | list[Strike]) -> list[tuple[int, int]]:
    return sorted((c.forecast_frame, c.contact) for c in strike_false_alarm_conflicts(clip, notes, [23]))


def _run_validation(clip: Clip, notes: list[Strike], corrected: list[Strike], kind: str) -> tuple[int, list[int], list[int], bool]:
    client = OpenAIResponsesFastVisionClient(FastActorConfig())
    prompts: list[str] = []

    def reply(*, prompt_text: str, **kwargs) -> str:
        prompts.append(prompt_text)
        rows, alarms = (notes, [23]) if len(prompts) == 1 else (corrected, [])
        payload = _assessment_json if kind == 'episode' else _incident_json
        return payload(33, strikes=[s.model_dump() for s in rows], false_alarms=alarms)

    client._request_function = reply
    result = (
        review_episode(client, clip, {'goal': 'defend'}, {}, Event(), controls=['q'], move_ids=[83, 91])
        if kind == 'episode'
        else analyze(client, clip, {'controls': ['q'], 'move_catalog': [{'id': 83}, {'id': 91}]}, Event())
    )
    return (
        len(prompts),
        result.false_alarms,
        [s.contact for s in result.strikes],
        any('Contradictory strike and false_alarms labels' in p for p in prompts),
    )


def _check_direct_memory(clip: Clip, notes: list[Strike], corrected: list[Strike], *, prune_eligible: bool) -> None:
    move83 = _seed_move(83, _ALARM.source, 'same move twice')
    move83.rejected = 3
    move83.recent_outcomes = [True, True, False, False, False]
    if not prune_eligible:
        move83.residuals = [99, 51]
    move91 = _seed_move(91, 'other:motion:1:2')
    mem = MotorMemory(moves=[move83, move91], serial=91, revision=7)
    digest = fingerprint(clip)
    before = mem.model_dump()

    rows = mem.advance(clip, notes, digest, false_alarms=[23])
    assert mem.model_dump() == before
    assert mem.revision == 7 and digest not in mem.reviewed
    assert move83.rejected == 3 and 83 in {m.number for m in mem.moves}
    assert any(r.get('frame') == 23 and r['status'] == 'conflicting_false_alarm' for r in rows)

    retry = mem.advance(clip, corrected, digest, false_alarms=[])
    assert [(r.get('contact'), r.get('error_ms')) for r in retry] == [(18, 0), (25, 0)]
    assert mem.advance(clip, corrected, digest, false_alarms=[]) == []


def test_disputed_earlier_contact_or_identity_conflict_never_explains_second_contact():
    earlier = [_note(10, 18, 'hit'), _note(10, 18, 'perfect')]
    later = [_note(19, 25, 'hit'), _note(19, 25, 'perfect')]
    both = earlier + later
    identity_dispute = [earlier[0], _note(10, 18, 'hit', move=91)] + later
    corrected = [earlier[0], later[0]]

    # 1) Conflict checks across boundary times (1540, 1545, 1510, 1509), identity dispute, clean controls, and positive controls.
    cases = [
        (both, (_FIRST, _ALARM), True),
        (both, (replace(_FIRST, contact_ms=1545), _ALARM), True),
        (both, (replace(_FIRST, contact_ms=1510), _ALARM), True),
        (identity_dispute, (_FIRST, _ALARM), True),
        (both, (replace(_FIRST, contact_ms=1509), _ALARM), True),
        (earlier[:1] + later, (_FIRST, _ALARM), True),
        (earlier + later[:1], (_FIRST, _ALARM), True),
        (corrected, (_FIRST, _ALARM), True),
        (both, (_FIRST, _ALT, _ALARM), False),
        (both, (replace(_FIRST, contact_ms=1750), _ALARM), False),
        (later, (_ALT, _ALARM), False),
    ]
    for notes, forecasts, should_conflict in cases:
        expected = [(23, 25)] if should_conflict else []
        for pair in (forecasts, forecasts[::-1]):
            clip = replace(_SAMPLED, forecasts=pair)
            for order in permutations(notes):
                assert _conflicts(clip, order) == expected

    # 2) Real dual validation paths (review_episode & analyze) + direct MotorMemory (normal & prune-eligible) forward & reverse.
    for notes in (both, identity_dispute, earlier + later[:1]):
        for reverse in (False, True):
            clip = replace(_SAMPLED, forecasts=_SAMPLED.forecasts[::-1]) if reverse else _SAMPLED
            ordered = notes[::-1] if reverse else notes
            for kind in ('episode', 'incident'):
                assert _run_validation(clip, ordered, corrected, kind) == (2, [], [18, 25], True)
            for prune_eligible in (False, True):
                _check_direct_memory(clip, ordered, corrected, prune_eligible=prune_eligible)


def test_bidirectional_ties_and_1ms_margins_never_count_as_independent_explanation():
    earlier = [_note(10, 18, 'hit'), _note(10, 18, 'perfect')]
    later_eq = [_note(20, 25, 'hit'), _note(20, 25, 'perfect')]
    later = [_note(19, 25, 'hit'), _note(19, 25, 'perfect')]

    f15_tie = replace(_FIRST, frame=15, ms=1450, contact_ms=1645)
    f12_tie = replace(_FIRST, frame=12, ms=1360)
    equal_notes = earlier + later_eq
    clean_first_notes = [_note(11, 18, 'hit')] + later

    cases = [
        # Two disputed contacts tied at (105, 150) on F15=1645; shifting by +/-1 ms flips strict winner cleanly.
        (equal_notes, (f15_tie, _ALARM), True),
        (equal_notes, (replace(f15_tie, contact_ms=1644), _ALARM), True),
        (equal_notes, (replace(f15_tie, contact_ms=1646), _ALARM), False),
        # Two unrefuted forecasts tied on CLEAN first strike at (0, 30) cannot explain weaker disputed second strike.
        (clean_first_notes, (_FIRST, f12_tie, _ALARM), True),
        (clean_first_notes, (_FIRST, f12_tie, _ALT, _ALARM), False),
        (clean_first_notes, (_FIRST, replace(f12_tie, contact_ms=1750), _ALARM), False),
        # Two unrefuted forecasts tied at (0, 30) on a single disputed strike also cannot explain it as a unique match.
        (
            [_note(21, 25, 'hit'), _note(21, 25, 'perfect')],
            (replace(_ALARM, frame=20, ms=1600, source='a:motion:1:2'), replace(_ALARM, frame=22, ms=1660, source='b:motion:1:2'), _ALARM),
            True,
        ),
    ]
    for notes, forecasts, should_conflict in cases:
        expected = [(23, 25)] if should_conflict else []
        for pair in (forecasts, forecasts[::-1]):
            clip = replace(_SAMPLED, forecasts=pair)
            for order in permutations(notes):
                assert _conflicts(clip, order) == expected
