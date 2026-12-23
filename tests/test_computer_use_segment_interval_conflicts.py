"""Pure synthetic regressions for same-segment forecast completeness and unique alarm binding in conflict detection."""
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
from src.computer_use.fast_actor.learning.strike_conflicts import (
    refutable_forecasts_by_frame,
    strike_false_alarm_conflicts,
)
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.move_clock import Forecast, MoveClock, Strike
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_move_clock import NOTE, film, trained
from tests.test_computer_use_strike_false_alarm_conflict import (
    _assessment_json,
    _incident_json,
    _make_clip,
    _seed_move,
    _strike_dict,
)


def _validate(clip: Clip, notes: list[Strike], alarm: int, kind: str) -> tuple[int, list[int], list[int], bool]:
    client = OpenAIResponsesFastVisionClient(FastActorConfig())
    prompts: list[str] = []
    payload = _assessment_json if kind == 'episode' else _incident_json

    def reply(*, prompt_text: str, **kwargs) -> str:
        prompts.append(prompt_text)
        labels, alarms = (notes, [alarm]) if len(prompts) == 1 else (notes[:1], [])
        return payload(clip.samples[-1].frame, strikes=[n.model_dump() for n in labels], false_alarms=alarms)

    client._request_function = reply
    ids = [1, 83, 91]
    res = (
        review_episode(client, clip, {'goal': 'defend'}, {}, Event(), controls=['q'], move_ids=ids)
        if kind == 'episode'
        else analyze(client, clip, {'controls': ['q'], 'move_catalog': [{'id': m} for m in ids]}, Event())
    )
    return (
        len(prompts),
        res.false_alarms,
        [s.contact for s in res.strikes],
        any('Contradictory strike and false_alarms labels' in p for p in prompts),
    )


def test_real_move_clock_incomplete_segment_forecast_never_explains_conflict_after_next_segment():
    seed = trained()
    seed.revision = 8
    seed.moves[0].rejected = 3
    seed.moves[0].recent_outcomes = [True, True, False, False, False]
    notes = [NOTE.model_copy(update=dict(move=1, windup=15, contact=25, outcome=o)) for o in ('hit', 'perfect')]

    def build_clip(end: int, gap: int) -> Clip:
        template = film(8)
        seq = template.samples[:16] + tuple(replace(s, frame=s.frame + 7, ms=s.ms + 280) for s in template.samples[9:24])
        frames = tuple(
            replace(s, segment=int(gap > 0 and s.frame > 25), ms=s.ms + (gap if s.frame > 25 else 0), motion=Motion())
            for s in seq
            if s.frame <= end
        )
        clock = MoveClock(seed.moves)
        clock.experimenting = True
        preds = tuple(hit for s in frames if (hit := clock.observe(s.frame, s.ms, s.segment, s.decode())))
        assert [(f.move, f.frame, f.contact_ms) for f in preds] == [(1, 16, 840), (1, 23, 1120)]
        return replace(template, samples=frames, forecasts=preds).after(9)

    for end, gap, should_conflict in (
        (25, 0, True),     # segment 0 stops at contact F25=1000ms (F23->1120ms incomplete)
        (26, 500, True),   # append segment 1 F26=1540ms: F23 still incomplete in segment 0
        (27, 0, True),     # segment 0 extends to 1080ms: still 40ms short of 1120ms
        (28, 0, False),    # segment 0 extends to 1120ms: F23 completes locally and explains F25
    ):
        clip = build_clip(end, gap)
        targets, ambiguous = refutable_forecasts_by_frame(clip)
        assert not ambiguous and sorted(targets) == ([16] if should_conflict else [16, 23])

        for count in (1, 2):
            for rev in (False, True):
                ordered = notes[:count][::-1] if rev else notes[:count]
                cand = replace(clip, forecasts=clip.forecasts[::-1]) if rev else clip
                got = [(c.forecast_frame, c.contact) for c in strike_false_alarm_conflicts(cand, ordered, [16], digest=fingerprint(cand))]
                assert got == ([(16, 25)] if should_conflict else [])

        for kind in ('episode', 'incident'):
            assert _validate(clip, notes, 16, kind) == (
                (2, [], [25], True) if should_conflict else (1, [16], [25, 25], False)
            )

        for prune_eligible in (False, True):
            mem = seed.model_copy(deep=True)
            move1 = mem.moves[0]
            if not prune_eligible:
                move1.residuals = [0]
            digest = fingerprint(clip)
            before = mem.model_dump()
            rows = mem.advance(clip, notes, digest, false_alarms=[16])
            if should_conflict:
                assert mem.model_dump() == before and move1.rejected == 3 and 1 in {m.number for m in mem.moves}
                assert any(r.get('frame') == 16 and r['status'] == 'conflicting_false_alarm' for r in rows)
                retry = mem.advance(clip, notes[:1], digest, false_alarms=[])
                assert [r['contact'] for r in retry if 'contact' in r] == [25]
                assert mem.advance(clip, notes[:1], digest, false_alarms=[]) == []
            else:
                assert mem.revision == 9 and move1.rejected == 4 and digest in mem.reviewed
                assert (1 in {m.number for m in mem.moves}) is (not prune_eligible)
                assert any(r.get('frame') == 16 and r['status'] == 'refuted' for r in rows)
                assert mem.advance(clip, notes[:1], digest, false_alarms=[]) == []


def test_segment_boundaries_same_frame_different_identity_and_false_cross_segment_tie():
    prefix = _make_clip([(i, 1000 + 30 * i, 1) for i in range(19, 26)])
    after = replace(prefix, samples=prefix.samples + _make_clip([(26, 2280, 2)]).samples)
    full = replace(prefix, samples=prefix.samples + _make_clip([(26, 1780, 1), (27, 1810, 1)]).samples)

    a = Forecast(83, 23, 1690, 1750, 0.79, 1.0, False, 'a:motion:1:2')
    b = Forecast(83, 21, 1630, 1751, 0.81, 1.0, False, 'b:motion:1:2')
    t1 = replace(b, frame=20, ms=1600, contact_ms=1720)
    t2 = replace(b, frame=22, ms=1660, contact_ms=1780, source='c:motion:1:2')
    other = replace(a, move=91, source='other:motion:1:2')
    hidden = replace(b, frame=23, ms=1690, contact_ms=1810)

    cases = [
        ('beyond_by_one_ms', after, 19, (a, b), True),
        ('boundary_exact', after, 19, (a, replace(b, contact_ms=1750)), False),
        ('within_by_one_ms', after, 19, (a, replace(b, contact_ms=1749)), False),
        ('completed_locally', full, 19, (a, b), False),
        ('same_source', after, 19, (a, replace(b, source=f'{fingerprint(after)}:motion:1:2')), True),
        ('different_move', after, 19, (a, replace(b, move=91)), True),
        ('at_240ms', after, 19, (a, replace(b, contact_ms=1990)), True),
        ('outside_240ms', after, 19, (a, replace(b, contact_ms=1991)), True),
        ('same_frame_after_cut', after, 19, (other, hidden), False),
        ('same_frame_duplicate', after, 19, (other, replace(other), hidden), False),
        ('tie_after_cut', after, 21, (a, t1, t2), False),
        ('tie_completed_locally', full, 21, (a, t1, t2), True),
    ]
    for name, base, windup, forecasts, want_conflict in cases:
        clip = replace(base, forecasts=forecasts)
        targets, ambiguous = refutable_forecasts_by_frame(clip)
        assert not ambiguous and targets[23] == forecasts[0], name
        notes = [Strike.model_validate(_strike_dict(83, windup, 25, outcome=o)) for o in ('hit', 'perfect')]

        for count in (1, 2):
            for seq in permutations(forecasts):
                alt = replace(base, forecasts=seq)
                for order in permutations(notes[:count]):
                    hits = strike_false_alarm_conflicts(alt, order, iter([23]), digest=fingerprint(alt))
                    assert [(c.forecast_frame, c.move, c.contact) for c in hits] == (
                        [(23, 83, 25)] if want_conflict else []
                    ), name

        if name in ('beyond_by_one_ms', 'boundary_exact', 'same_frame_after_cut', 'tie_after_cut', 'tie_completed_locally'):
            for kind in ('episode', 'incident'):
                assert _validate(clip, notes, 23, kind) == (
                    (2, [], [25], True) if want_conflict else (1, [23], [25, 25], False)
                ), (name, kind)

        m83, m91 = _seed_move(83, a.source), _seed_move(91, other.source)
        mem = MotorMemory(moves=[m83, m91], serial=91, revision=7)
        digest = fingerprint(clip)
        before = mem.model_dump()
        rows = mem.advance(clip, notes, digest, false_alarms=[23])
        if want_conflict:
            assert mem.model_dump() == before
            assert any(r.get('frame') == 23 and r.get('move') == 83 and r['status'] == 'conflicting_false_alarm' for r in rows)
        else:
            assert mem.revision == 8 and (m83.rejected, m91.rejected) == ((0, 1) if forecasts[0].move == 91 else (1, 0))
            assert any(r.get('frame') == 23 and r.get('move') == forecasts[0].move and r['status'] == 'refuted' for r in rows)
