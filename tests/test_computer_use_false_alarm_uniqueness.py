"""Portable regressions for frame-keyed false-alarm uniqueness across schemas, checks, and MotorMemory.advance."""
from __future__ import annotations

from dataclasses import replace

import cv2
from jsonschema import Draft202012Validator
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.incident_review import IncidentReview, _constrain_incident
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints, timeline
from src.computer_use.fast_actor.learning.strike_attribution import plan_advance_batch
from src.computer_use.fast_actor.learning.strike_conflicts import refutable_forecasts_by_frame
from src.computer_use.realtime.move_clock import Forecast, Move, Prefix, Strike
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_review_evidence import _assessment_payload


def _samples(count: int = 20, *, textured: bool = False) -> tuple[Sample, ...]:
    rng = np.random.default_rng(77)
    rows = []
    for i in range(1, count + 1):
        if textured:
            img = rng.integers(0, 255, (112, 192, 3), dtype=np.uint8)
            jpeg = cv2.imencode('.jpg', img)[1].tobytes()
        else:
            jpeg = b''
        rows.append(Sample(i, i * 100, 1, jpeg, 0.9, None, Motion(), 1))
    return tuple(rows)


def _move(num: int) -> Move:
    return Move(
        number=num,
        name=f'move_{num}',
        prefixes=[Prefix(source=f'origin-{num}:motion:1:2', width=4, height=4, lead_ms=180, threshold=0.6, features='02' * 64)],
    )


def _fc(move: int, frame: int, contact_ms: int, *, source: str | None = None, score: float = 0.8) -> Forecast:
    return Forecast(move, frame, frame * 100, contact_ms, score, 1.0, True, source=source or f'origin-{move}:motion:1:2')


def _hyp(key_char: str, frame: int, contact_ms: int, *, score: float = 0.8) -> Forecast:
    return Forecast(None, frame, frame * 100, contact_ms, score, 1.0, False, source='impact', subject=3, impact_key=key_char * 32)


def _strike(move: int, windup: int, contact: int, *, outcome: str = 'guard') -> Strike:
    return Strike(
        move=move, name=f'move_{move}', windup=windup, contact=contact,
        box=dict(left=250, top=150, right=750, bottom=850),
        outcome=outcome, evidence='synthetic strike', clear=True,
    )


def _check_both_schemas(clip: Clip, alarm: int, *, expected_unique: bool, expected_enum: list[int] | None):
    _, payload, ids = timeline(clip, max_frames=18)
    ev_frame = max(ids)
    for cls, constrain, body in (
        (Assessment, evidence_constraints(ids, clip), _assessment_payload(evidence_frame=ev_frame, false_alarms=[alarm])),
        (IncidentReview, _constrain_incident(ids, clip, ()), dict(
            state='unclear', evidence_frame=ev_frame, evidence='synthetic',
            response_effect='unknown', next_test='reobserve', verify='observe cue',
            false_alarms=[alarm], strikes=[], designs=[], hook_proposals=[], counter_proposals=[],
        )),
    ):
        schema = cls.model_json_schema()
        constrain(schema)
        spec = schema['properties']['false_alarms']
        if expected_enum:
            assert spec['items']['enum'] == expected_enum
        else:
            assert spec.get('maxItems') == 0 and 'enum' not in spec['items']
        assert Draft202012Validator(spec).is_valid([alarm]) is expected_unique
        parsed = cls.model_validate(body)
        if expected_unique:
            parsed.check(ids, set(), clip=clip) if cls is Assessment else parsed.check(ids, clip=clip)
        else:
            with pytest.raises(ValueError, match='non-candidate false_alarms'):
                parsed.check(ids, set(), clip=clip) if cls is Assessment else parsed.check(ids, clip=clip)
    return payload


def test_same_frame_mixed_hidden_impact_and_dual_impacts_blocked_in_forward_and_reverse_orders():
    samples = _samples(20)
    # 1) Frame 2 has named move 1 + hidden impact 'a' (truncated by 2-candidate cap); frame 10 has unique move 3.
    mixed_fwd = Clip(samples, (), (), (), forecasts=(_fc(1, 2, 400), _hyp('a', 2, 500), _fc(3, 10, 1200)))
    mixed_rev = replace(mixed_fwd, forecasts=tuple(reversed(mixed_fwd.forecasts)))

    for clip in (mixed_fwd, mixed_rev):
        payload = _check_both_schemas(clip, 2, expected_unique=False, expected_enum=[10])
        assert any(r['frame'] == 2 for r in payload['candidate_phases'])
        _check_both_schemas(clip, 10, expected_unique=True, expected_enum=[10])

        # Direct MotorMemory.advance without review check must NOT refute move 1 or hidden impact 'a' on frame 2,
        # must NOT consume digest/revision, and must allow same-digest retry on [10] (idempotent thereafter).
        mem = MotorMemory(moves=[_move(1), _move(3)], serial=3)
        rows = mem.advance(clip, [], 'same', false_alarms=[2])
        assert rows == [dict(frame=2, status='ambiguous_false_alarm')]
        assert mem.refuted_impacts == [] and mem.reviewed == [] and mem.revision == 0
        assert all(m.rejected == 0 and m.recent_outcomes == [] for m in mem.moves)
        rows_retry = mem.advance(clip, [], 'same', false_alarms=[10])
        assert rows_retry == [dict(move=3, frame=10, status='refuted', score=0.8)]
        assert mem.reviewed == ['same'] and mem.revision == 1
        assert next(m for m in mem.moves if m.number == 3).rejected == 1
        assert next(m for m in mem.moves if m.number == 1).rejected == 0
        assert mem.advance(clip, [], 'same', false_alarms=[10]) == []
        assert next(m for m in mem.moves if m.number == 3).rejected == 1

        # Neighbor frame 10 refutes ONLY move 3.
        mem_ok = MotorMemory(moves=[_move(1), _move(3)], serial=3)
        rows_ok = mem_ok.advance(clip, [], 'direct-neighbor', false_alarms=[10])
        assert [r['status'] for r in rows_ok] == ['refuted'] and rows_ok[0]['move'] == 3
        assert next(m for m in mem_ok.moves if m.number == 3).rejected == 1
        assert next(m for m in mem_ok.moves if m.number == 1).rejected == 0

    # 2) Two distinct impacts on frame 2 -> blocked; single impact on frame 2 -> allowed and refuted once.
    two_imp = Clip(samples, (), (), (), forecasts=(_hyp('b', 2, 400), _hyp('a', 2, 500)))
    for clip in (two_imp, replace(two_imp, forecasts=tuple(reversed(two_imp.forecasts)))):
        _check_both_schemas(clip, 2, expected_unique=False, expected_enum=None)
        mem = MotorMemory(moves=[_move(1)], serial=1)
        rows = mem.advance(clip, [], 'direct-two-imp', false_alarms=[2])
        assert rows == [dict(frame=2, status='ambiguous_false_alarm')]
        assert mem.refuted_impacts == []

    one_imp = replace(two_imp, forecasts=two_imp.forecasts[:1])
    _check_both_schemas(one_imp, 2, expected_unique=True, expected_enum=[2])
    mem_one = MotorMemory(moves=[_move(1)], serial=1)
    rows_one = mem_one.advance(one_imp, [], 'direct-one-imp', false_alarms=[2])
    assert rows_one == [dict(impact_key='b' * 32, frame=2, status='refuted_impact', score=0.8)]
    assert mem_one.refuted_impacts == ['b' * 32]


def test_same_frame_two_moves_preserves_unpressed_receipt_blocks_alarm_and_keeps_positive_matching():
    samples = _samples(20, textured=True)
    f6 = _fc(6, 5, 700)
    f7 = _fc(7, 5, 700)
    # Move 7 pressed & executed, move 6 unpressed/replaced on the exact same frame 5.
    trial7 = dict(frame=5, policy=1, reason='timed_guard', move=7, control='f', companion=None,
                  hold_ms=140, lead_ms=100, state='finished', presses={'f': 1}, predicted_ms=700)
    edges = (Edge(600, 1, 'f', True, 0, 0, 5), Edge(740, 1, 'f', False, 0, 0, None))
    clip = Clip(samples, edges, (), (trial7,), forecasts=(f6, f7))

    # Schema & check block frame 5 while timeline still shows both distinct predictions and guard_pressed states.
    payload = _check_both_schemas(clip, 5, expected_unique=False, expected_enum=None)
    assert sorted((r['move'], r['guard_pressed']) for r in payload['candidate_phases']) == [(6, False), (7, True)]

    # Direct advance with false_alarms=[5] must NOT refute either move 6 or move 7,
    # AND must NOT swallow legitimate positive normal-defense matching on move 7!
    mem = MotorMemory(moves=[_move(6), _move(7)], serial=7)
    s7 = _strike(7, 5, 7, outcome='guard')
    rows = mem.advance(clip, [s7], 'direct-same-frame', false_alarms=[5])
    assert rows[0] == dict(frame=5, status='ambiguous_false_alarm')
    row_s7 = next(r for r in rows if r.get('contact') == 7)
    assert row_s7['move'] == 7 and row_s7['timing_result'] == 'guard' and row_s7['error_ms'] == 0
    m6 = next(m for m in mem.moves if m.number == 6)
    m7 = next(m for m in mem.moves if m.number == 7)
    assert m6.rejected == 0 and m6.recent_outcomes == []
    assert m7.rejected == 0 and [(t.result, t.actual_ms) for t in m7.trials] == [('guard', 100)]

    # Both moves can positively match their own same-frame forecasts without colliding in either order.
    s6 = _strike(6, 5, 8, outcome='miss')
    for ordered in ([s6, s7], [s7, s6]):
        mem_both = MotorMemory(moves=[_move(6), _move(7)], serial=7)
        rows_b = mem_both.advance(clip, ordered, 'both-pos')
        by_m = {r['move']: r for r in rows_b if 'contact' in r}
        assert by_m[6]['error_ms'] == 100 and by_m[7]['error_ms'] == 0
        assert [(t.result, t.actual_ms) for t in next(m for m in mem_both.moves if m.number == 7).trials] == [('guard', 100)]


def test_ambiguous_alarm_does_not_break_pure_conflict_retry_and_exact_duplicate_forecast_never_double_credits():
    samples = _samples(20, textured=True)
    # 1) Pure conflict on unique frame 10 + ambiguous alarm on frame 2 -> must NOT burn reviewed on pure conflict!
    f_amb_a = _fc(1, 2, 400)
    f_amb_b = _hyp('a', 2, 500)
    f_clean = _fc(3, 10, 1200)
    clip_retry = Clip(samples, (), (), (), forecasts=(f_amb_a, f_amb_b, f_clean))
    mem = MotorMemory(moves=[_move(1), _move(3)], serial=3)
    before = mem.model_dump()
    s3 = _strike(3, 10, 12, outcome='guard')
    rows_c = mem.advance(clip_retry, [s3], 'retry-clip', false_alarms=[2, 10])
    assert any(r.get('status') == 'conflicting_false_alarm' and r.get('frame') == 10 for r in rows_c)
    assert mem.model_dump() == before
    # Retrying after removing the conflicting alarm succeeds cleanly.
    rows_ok = mem.advance(clip_retry, [s3], 'retry-clip', false_alarms=[])
    assert any(r.get('move') == 3 and r.get('error_ms') == 0 for r in rows_ok)

    # 2) Exact equivalent duplicate Forecast copy on frame 5: NOT ambiguous, NOT double-refuted, NOT double-credited.
    f_single = _fc(3, 5, 700)
    clip_dup = Clip(samples, (), (), (), forecasts=(f_single, replace(f_single)))
    unique_targets, ambiguous = refutable_forecasts_by_frame(clip_dup)
    assert unique_targets == {5: f_single} and ambiguous == frozenset()
    _check_both_schemas(clip_dup, 5, expected_unique=True, expected_enum=[5])

    mem_ref = MotorMemory(moves=[_move(3)], serial=3)
    rows_ref = mem_ref.advance(clip_dup, [], 'dup-refute', false_alarms=[5, 5])
    assert rows_ref == [dict(move=3, frame=5, status='refuted', score=0.8)]
    assert mem_ref.moves[0].rejected == 1 and mem_ref.moves[0].recent_outcomes == [False]

    mem_pos = MotorMemory(moves=[_move(3)], serial=3)
    rows_pos = mem_pos.advance(clip_dup, [_strike(3, 5, 7, outcome='guard')], 'dup-pos')
    assert rows_pos[0]['error_ms'] == 0
    assert mem_pos.moves[0].residuals == [0] and mem_pos.moves[0].recent_outcomes == [True]

    # 3) Serialized Forecast with list-typed region/scales fields must stay hash-safe in batch attribution and dedupe.
    f_list = replace(f_single, region=[1, 2, 3, 4], scales=[1, 1])  # type: ignore[arg-type]
    f_tuple = replace(f_single, region=(1, 2, 3, 4), scales=(1, 1))
    clip_json_like = Clip(samples, (), (), (), forecasts=(f_list, f_tuple))
    unique_j, amb_j = refutable_forecasts_by_frame(clip_json_like)
    assert list(unique_j) == [5] and amb_j == frozenset()
    mem_j = MotorMemory(moves=[_move(3)], serial=3)
    rows_j = mem_j.advance(clip_json_like, [_strike(3, 5, 7, outcome='guard')], 'json-fields')
    assert rows_j[0]['error_ms'] == 0 and mem_j.moves[0].residuals == [0]


def test_pure_ambiguous_false_alarm_preserves_state_and_retry_while_mixed_and_empty_commit():
    base_clip = Clip(_samples(20, textured=True), (), (), (), forecasts=(_fc(1, 2, 400), _hyp('a', 2, 500), _fc(3, 10, 1200)))
    rev_clip = replace(base_clip, forecasts=tuple(reversed(base_clip.forecasts)))

    def fresh_mem() -> MotorMemory:
        old = _move(9)
        old.rejected = 4
        return MotorMemory(moves=[old, _move(3), _move(1)], serial=9, revision=7)

    # 1) Pure ambiguous alarm ([2] or [2, 2], forward or reversed forecasts) must NOT mutate state, burn reviewed, or prune move 9.
    for clip in (base_clip, rev_clip):
        digest = fingerprint(clip)
        for bad_alarms in ([2], [2, 2]):
            mem = fresh_mem()
            before = mem.model_dump()
            rows = mem.advance(clip, [], digest, false_alarms=bad_alarms)
            assert rows == [dict(frame=2, status='ambiguous_false_alarm')]
            assert mem.model_dump() == before
            assert mem.revision == 7 and digest not in mem.reviewed
            assert any(m.number == 9 for m in mem.moves)

            # Retry with valid [10] on same memory & digest matches fresh memory and deduplicates on repeat.
            rows_retry = mem.advance(clip, [], digest, false_alarms=[10])
            ref_mem = fresh_mem()
            rows_ref = ref_mem.advance(clip, [], digest, false_alarms=[10])
            assert rows_retry == rows_ref == [dict(move=3, frame=10, status='refuted', score=0.8)]
            assert mem.model_dump() == ref_mem.model_dump()
            assert next(m for m in mem.moves if m.number == 3).rejected == 1
            assert mem.advance(clip, [], digest, false_alarms=[10]) == []

        # Retry with clean positive strike after ambiguous [2] also matches fresh memory and deduplicates on repeat.
        mem_pos = fresh_mem()
        before_pos = mem_pos.model_dump()
        assert mem_pos.advance(clip, [], digest, false_alarms=[2]) == [dict(frame=2, status='ambiguous_false_alarm')]
        assert mem_pos.model_dump() == before_pos
        strike3 = _strike(3, 10, 12, outcome='guard')
        rows_pos = mem_pos.advance(clip, [strike3], digest, false_alarms=[])
        ref_pos = fresh_mem()
        rows_pos_ref = ref_pos.advance(clip, [strike3], digest, false_alarms=[])
        assert rows_pos == rows_pos_ref
        assert rows_pos[0]['move'] == 3 and rows_pos[0]['status'] == 'calibrated' and rows_pos[0]['error_ms'] == 0
        assert mem_pos.model_dump() == ref_pos.model_dump()
        assert mem_pos.advance(clip, [strike3], digest, false_alarms=[]) == []

    # 2) Controls: mixed [2, 10], mixed strike + [2], and empty review [] still commit normally.
    digest = fingerprint(base_clip)
    mem_mix_alarm = fresh_mem()
    rows_mix_alarm = mem_mix_alarm.advance(base_clip, [], digest, false_alarms=[2, 10])
    assert rows_mix_alarm == [
        dict(frame=2, status='ambiguous_false_alarm'),
        dict(move=3, frame=10, status='refuted', score=0.8),
    ]
    assert mem_mix_alarm.revision == 8 and digest in mem_mix_alarm.reviewed
    assert next(m for m in mem_mix_alarm.moves if m.number == 3).rejected == 1
    assert mem_mix_alarm.advance(base_clip, [], digest, false_alarms=[2, 10]) == []

    mem_mix_strike = fresh_mem()
    rows_mix_strike = mem_mix_strike.advance(base_clip, [_strike(3, 10, 12, outcome='guard')], digest, false_alarms=[2])
    assert rows_mix_strike[0] == dict(frame=2, status='ambiguous_false_alarm')
    assert any(r.get('move') == 3 and r.get('error_ms') == 0 for r in rows_mix_strike)
    assert mem_mix_strike.revision == 8 and digest in mem_mix_strike.reviewed

    mem_empty = fresh_mem()
    assert mem_empty.advance(base_clip, [], digest, false_alarms=[]) == []
    assert mem_empty.revision == 8 and digest in mem_empty.reviewed
    assert all(m.number != 9 for m in mem_empty.moves)


def test_ambiguous_alarm_with_only_quarantined_contacts_and_press_only_preserves_retry_and_audit():
    samples = _samples(20, textured=True)
    base_fcs = (_fc(1, 2, 400), _hyp('a', 2, 500), _fc(3, 10, 1200))
    history = [f'previous-{i:02}' for i in range(64)]
    amb = dict(frame=2, status='ambiguous_false_alarm')

    def fresh_mem() -> MotorMemory:
        old = _move(9)
        old.rejected = 4
        return MotorMemory(moves=[old, _move(3), _move(1)], serial=9, revision=7, reviewed=list(history))

    def make_clip(*, reverse: bool, losses: tuple[int, ...] = (), pressed: bool = False, extra: tuple[Forecast, ...] = ()) -> Clip:
        by_confirm = {fr + 1: Loss(fr, fr * 100, (fr + 1) * 100, 0.9 - i * 0.2, 0.7 - i * 0.2) for i, fr in enumerate(losses)}
        s_rows = tuple(replace(s, loss=by_confirm.get(s.frame)) for s in samples)
        trial = dict(frame=10, policy=1, reason='timed_guard', move=3, control='f', companion=None,
                     hold_ms=140, lead_ms=100, state='finished', presses={'f': 1}, predicted_ms=1200)
        edges = (Edge(1100, 1, 'f', True, 0, 0, 10), Edge(1240, 1, 'f', False, 0, 0, None))
        fcs = base_fcs + extra
        return Clip(s_rows, edges if pressed else (), (), (trial,) if pressed else (), forecasts=fcs[::-1] if reverse else fcs)

    for reverse in (False, True):
        # 1) prior, forecast_prior, and multiple losses: full diagnostics, zero mutation, same-digest retry calibrates.
        for losses, notes, alarms, status in (
            ((11,), [_strike(3, 10, 13, outcome='hit')], [2], 'ambiguous_prior_loss'),
            ((11,), [_strike(3, 12, 14, outcome='hit')], [2, 2], 'ambiguous_prior_loss'),
            ((11, 13), [_strike(3, 10, 12, outcome='hit')], [2], 'ambiguous_multiple_losses'),
        ):
            clip = make_clip(reverse=reverse, losses=losses)
            digest = fingerprint(clip)
            mem = fresh_mem()
            before = mem.model_dump()
            rows = mem.advance(clip, notes, digest, alarms)
            assert rows.count(amb) == 1 and any(r['status'] == status for r in rows)
            assert mem.model_dump() == before and mem.reviewed[0] == 'previous-00' and any(m.number == 9 for m in mem.moves)

            good = [_strike(3, 10, 11, outcome='hit')]
            ref = fresh_mem()
            expected = ref.advance(clip, good, digest, [])
            retry = mem.advance(clip, good, digest, [])
            assert retry == expected and mem.model_dump() == ref.model_dump()
            assert next(m for m in mem.moves if m.number == 3).residuals == [-100]
            assert mem.advance(clip, good, digest, []) == []

        # 2) Shared loss (2 hits competing for f12): both note orders block commit; adding independent strike commits.
        shared_clip = make_clip(reverse=reverse, losses=(12,), extra=(_fc(1, 15, 1700),))
        shared_digest = fingerprint(shared_clip)
        pair = [_strike(1, 9, 11, outcome='hit'), _strike(3, 10, 13, outcome='hit')]
        for notes in (pair, pair[::-1]):
            mem_s = fresh_mem()
            before_s = mem_s.model_dump()
            rows_s = mem_s.advance(shared_clip, notes, shared_digest, [2])
            assert rows_s.count(amb) == 1
            assert [r.get('loss_frames') for r in rows_s if r['status'] == 'ambiguous_shared_loss'] == [[12], [12]]
            assert mem_s.model_dump() == before_s
            fix_hit = [_strike(3, 10, 12, outcome='hit')]
            ref_s = fresh_mem()
            assert mem_s.advance(shared_clip, fix_hit, shared_digest, []) == ref_s.advance(shared_clip, fix_hit, shared_digest, [])
            assert mem_s.model_dump() == ref_s.model_dump() and next(m for m in mem_s.moves if m.number == 3).residuals == [0]

            mix_notes = [*notes, _strike(1, 15, 17, outcome='guard')]
            mem_mix, ref_mix = fresh_mem(), fresh_mem()
            rows_mix = mem_mix.advance(shared_clip, mix_notes, shared_digest, [2])
            clean_mix = ref_mix.advance(shared_clip, mix_notes, shared_digest, [])
            assert rows_mix.count(amb) == 1 and [r for r in rows_mix if r != amb] == clean_mix
            assert mem_mix.revision == 8 and mem_mix.model_dump() == ref_mix.model_dump()

        # 3) press_only: retains read-only guard_audit (press_ms=1100, ambiguous_or_no_hit) without mutating memory.
        pressed = make_clip(reverse=reverse, pressed=True)
        p_digest = fingerprint(pressed)
        baseline = fresh_mem().advance(pressed, [], p_digest, [])
        mem_p = fresh_mem()
        before_p = mem_p.model_dump()
        rows_p = mem_p.advance(pressed, [], p_digest, [2])
        audits = [r for r in rows_p if r['status'] == 'guard_audit']
        assert rows_p.count(amb) == 1 and audits == baseline and audits[0]['press_ms'] == 1100
        assert mem_p.model_dump() == before_p
        assert mem_p.advance(pressed, [], p_digest, [10])[0]['status'] == 'refuted'

        # 4) Positive controls: independent impact alarm + quarantined hit commits; no-alarm quarantined hit commits as before.
        imp_clip = make_clip(reverse=reverse, losses=(11,), extra=(_hyp('b', 15, 1700),))
        mem_imp = fresh_mem()
        rows_imp = mem_imp.advance(imp_clip, [_strike(3, 10, 13, outcome='hit')], fingerprint(imp_clip), [2, 15])
        assert any(r['status'] == 'refuted_impact' for r in rows_imp) and any(r['status'] == 'ambiguous_prior_loss' for r in rows_imp)
        assert mem_imp.revision == 8

        prior_only = make_clip(reverse=reverse, losses=(11,))
        mem_no_amb = fresh_mem()
        rows_no_amb = mem_no_amb.advance(prior_only, [_strike(3, 10, 13, outcome='hit')], fingerprint(prior_only), [])
        assert any(r['status'] == 'ambiguous_prior_loss' for r in rows_no_amb) and mem_no_amb.revision == 8


def test_single_pass_false_alarm_iterator_matches_list_for_retry_mixed_and_conflict():
    clip = Clip(_samples(20, textured=True), (), (), (), forecasts=(_fc(1, 2, 400), _hyp('a', 2, 500), _fc(3, 10, 1200)))
    s3 = _strike(3, 10, 12, outcome='guard')
    # 1) Direct plan_advance_batch and advance with single-use iter([2]) match list [2], then retry iter([10]).
    p_it = plan_advance_batch(clip, [], {1: _move(1), 3: _move(3)}, [], 'same', iter([2]))
    p_ls = plan_advance_batch(clip, [], {1: _move(1), 3: _move(3)}, [], 'same', [2])
    assert p_it == p_ls and not p_it.admitted and p_it.alarm_frames == frozenset({2})
    m_it, m_ls = MotorMemory(moves=[_move(1), _move(3)], serial=3), MotorMemory(moves=[_move(1), _move(3)], serial=3)
    assert m_it.advance(clip, [], 'same', iter([2])) == m_ls.advance(clip, [], 'same', [2]) == [dict(frame=2, status='ambiguous_false_alarm')]
    assert m_it.revision == 0 and m_it.reviewed == [] and m_it.model_dump() == m_ls.model_dump()
    assert m_it.advance(clip, [], 'same', iter([10])) == m_ls.advance(clip, [], 'same', [10]) == [dict(move=3, frame=10, status='refuted', score=0.8)]
    assert m_it.revision == 1 and m_it.reviewed == ['same'] and m_it.model_dump() == m_ls.model_dump()
    # 2) Mixed iter([2, 10]) matches list [2, 10]; conflicting iter([10]) with same-move s3 writes nothing and stays retryable.
    mx_it, mx_ls = MotorMemory(moves=[_move(1), _move(3)], serial=3), MotorMemory(moves=[_move(1), _move(3)], serial=3)
    assert mx_it.advance(clip, [], 'mix', iter([2, 10])) == mx_ls.advance(clip, [], 'mix', [2, 10])
    assert mx_it.model_dump() == mx_ls.model_dump() and next(m for m in mx_it.moves if m.number == 3).rejected == 1
    cf_it, cf_ls = MotorMemory(moves=[_move(1), _move(3)], serial=3), MotorMemory(moves=[_move(1), _move(3)], serial=3)
    before = cf_it.model_dump()
    r_it, r_ls = cf_it.advance(clip, [s3], 'cf', iter([10])), cf_ls.advance(clip, [s3], 'cf', [10])
    assert r_it == r_ls and any(r.get('status') == 'conflicting_false_alarm' for r in r_it)
    assert cf_it.model_dump() == cf_ls.model_dump() == before and cf_it.advance(clip, [s3], 'cf', iter([]))
