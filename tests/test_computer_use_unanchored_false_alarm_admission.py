"""Pure synthetic regressions for unanchored/incomplete false-alarm admission and missing confirmation frames."""
from __future__ import annotations

from dataclasses import replace
from itertools import product
from threading import Event

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.incident_review import analyze
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Loss
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.review import review_candidates, review_episode
from src.computer_use.fast_actor.learning.strike_attribution import plan_advance_batch
from src.computer_use.fast_actor.learning.strike_conflicts import (
    classify_forecast_alarms,
    refutable_forecasts_by_frame,
)
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.move_clock import Forecast, MoveClock
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_false_alarm_uniqueness import _move
from tests.test_computer_use_move_clock import NOTE, film, trained
from tests.test_computer_use_strike_false_alarm_conflict import _assessment_json, _incident_json


def _seed_memory() -> MotorMemory:
    seed = trained()
    seed.revision = 8
    seed.moves[0].rejected = 3
    seed.moves[0].recent_outcomes = [True, True, False, False, False]
    seed.reviewed = [f'old-{i:02}' for i in range(64)]
    seed.serial = 9
    stale = _move(9)
    stale.rejected = 4
    stale.last_observed = 1
    seed.moves.append(stale)
    return seed


def _build_move_clock_clip(end: int, gap: int, seed: MotorMemory) -> Clip:
    template = film(8)
    seq = template.samples[:16] + tuple(replace(s, frame=s.frame + 7, ms=s.ms + 280) for s in template.samples[9:24])
    frames = tuple(
        replace(s, segment=int(gap > 0 and s.frame > 25), ms=s.ms + (gap if s.frame > 25 else 0), motion=Motion())
        for s in seq
        if s.frame <= end
    )
    clock = MoveClock(seed.moves[:1])
    clock.experimenting = True
    preds = tuple(hit for s in frames if (hit := clock.observe(s.frame, s.ms, s.segment, s.decode())))
    assert [(f.move, f.frame, f.contact_ms) for f in preds] == [(1, 16, 840), (1, 23, 1120)]
    return replace(template, samples=frames, forecasts=preds).after(9)


def _review_path_check(clip: Clip, kind: str) -> tuple[int, list[int]]:
    client = OpenAIResponsesFastVisionClient(FastActorConfig())
    prompts: list[str] = []
    payload = _assessment_json if kind == 'episode' else _incident_json

    def reply(*, prompt_text: str, **kwargs) -> str:
        prompts.append(prompt_text)
        return payload(clip.samples[-1].frame, strikes=[], false_alarms=[23] if len(prompts) == 1 else [16])

    client._request_function = reply
    res = (
        review_episode(client, clip, {'goal': 'defend'}, {}, Event(), controls=['q'], move_ids=[1, 9])
        if kind == 'episode'
        else analyze(client, clip, {'controls': ['q'], 'move_catalog': [{'id': 1}]}, Event())
    )
    return len(prompts), res.false_alarms


def test_unanchored_or_incomplete_false_alarm_matrix_and_controls():
    seed = _seed_memory()
    right = [NOTE.model_copy(update=dict(move=1, windup=15, contact=25, outcome='hit'))]
    clips = {
        'stop': _build_move_clock_clip(25, 0, seed),
        'next_segment': _build_move_clock_clip(26, 500, seed),
        'own_complete': _build_move_clock_clip(28, 0, seed),
    }

    for (name, orig), missing, kind, reverse in product(
        clips.items(), (False, True), ('named', 'impact'), (False, True)
    ):
        f16, f23 = orig.forecasts
        if kind == 'impact':
            f23 = replace(f23, move=None, impact_key='d' * 32, subject=4, source='impact', validated=False)
        clip = replace(
            orig,
            samples=tuple(s for s in orig.samples if not missing or s.frame != 23),
            forecasts=(f23, f16) if reverse else (f16, f23),
        )
        valid = name == 'own_complete' and not missing
        digest = fingerprint(clip)

        classified = classify_forecast_alarms(clip)
        refutable, ambiguous = refutable_forecasts_by_frame(clip)
        candidates = sorted(f.frame for f in review_candidates(clip))
        assert not ambiguous
        assert sorted(refutable) == candidates == ([16, 23] if valid else [16])
        assert classified.incomplete == (frozenset() if valid else frozenset({23}))

        mem = seed.model_copy(deep=True)
        before = mem.model_dump()
        plan = plan_advance_batch(
            clip, (), {m.number: m for m in mem.moves}, mem.refuted_impacts, digest, iter((23, 23)),
        )
        rows = mem.advance(clip, (), digest, iter((23, 23)))
        if valid:
            expected_status = 'refuted' if kind == 'named' else 'refuted_impact'
            assert plan.admitted and mem.revision == 9 and digest in mem.reviewed
            assert [(r.get('frame'), r.get('contact'), r['status']) for r in rows] == [(23, None, expected_status)]
        else:
            assert not plan.admitted and plan.cited_incomplete_alarms == frozenset({23})
            assert mem.model_dump() == before and mem.revision == 8 and mem.reviewed[0] == 'old-00'
            assert [m.number for m in mem.moves] == [1, 9] and mem.moves[0].rejected == 3
            assert rows == [dict(frame=23, status='incomplete_false_alarm')]

            # Same-digest retry commits once and matches fresh memory, then deduplicates.
            fresh = seed.model_copy(deep=True)
            expected_retry = fresh.advance(clip, right, digest, ())
            retry_rows = mem.advance(clip, right, digest, ())
            assert retry_rows == expected_retry and mem.model_dump() == fresh.model_dump()
            assert mem.advance(clip, right, digest, ()) == []

            # Mixed valid + invalid alarm commits valid F16 once without writing F23.
            mem_mix, mem_ref = seed.model_copy(deep=True), seed.model_copy(deep=True)
            tracked_mix = mem_mix.moves[0]
            mix_rows = mem_mix.advance(clip, (), digest, iter((23, 16, 23)))
            ref_rows = mem_ref.advance(clip, (), digest, iter((16,)))
            assert mem_mix.model_dump() == mem_ref.model_dump() and tracked_mix.rejected == 4
            assert mem_mix.moves == []
            assert [r for r in mix_rows if r.get('frame') == 16] == ref_rows
            assert [r for r in mix_rows if r.get('frame') == 23] == [dict(frame=23, status='incomplete_false_alarm')]

            # Mixed positive strike + invalid alarm commits identically to clean strike.
            mem_pos, mem_clean = seed.model_copy(deep=True), seed.model_copy(deep=True)
            pos_rows = mem_pos.advance(clip, right, digest, iter((23,)))
            clean_rows = mem_clean.advance(clip, right, digest, iter(()))
            assert mem_pos.model_dump() == mem_clean.model_dump()
            assert [r for r in pos_rows if r.get('frame') != 23] == clean_rows

        if not reverse and kind == 'named' and name != 'stop':
            for path in ('episode', 'incident'):
                assert _review_path_check(clip, path) == ((1, [23]) if valid else (2, [16]))

    # Normal empty review and unrelated non-forecast frames keep their existing commit semantics.
    for name, orig in clips.items():
        for alarms in ((), (999,)):
            mem = seed.model_copy(deep=True)
            rows = mem.advance(orig, (), fingerprint(orig), iter(alarms))
            assert rows == [] and mem.revision == 9 and fingerprint(orig) in mem.reviewed
            assert [m.number for m in mem.moves] == [1], (name, alarms)


def test_missing_peak_or_intermediate_frames_still_refutable_while_same_frame_complete_and_ambiguous_stay_distinct():
    seed = _seed_memory()
    own = _build_move_clock_clip(28, 0, seed)
    f16, f23 = own.forecasts
    # Drop peak_frame and intermediate frames (24..27), keeping confirmation frame 23 and segment end 28 (1120ms).
    sparse_samples = tuple(
        s for s in own.samples if s.frame not in {f23.peak_frame, 24, 25, 26, 27}
    )
    assert any(s.frame == 23 for s in sparse_samples) and any(s.frame == 28 for s in sparse_samples)
    sparse = replace(own, samples=sparse_samples)
    targets, amb = refutable_forecasts_by_frame(sparse)
    assert not amb and sorted(targets) == [16, 23]
    mem_sparse = seed.model_copy(deep=True)
    tracked_sparse = mem_sparse.moves[0]
    rows_sparse = mem_sparse.advance(sparse, (), fingerprint(sparse), iter((23,)))
    assert rows_sparse == [dict(move=1, frame=23, status='refuted', score=f23.score)]
    assert mem_sparse.revision == 9 and tracked_sparse.rejected == 4 and mem_sparse.moves == []

    # Same-frame unique complete target + canonical duplicate (list scales) + incomplete sibling stays refutable once.
    nxt = _build_move_clock_clip(26, 500, seed)
    nf16, nf23 = nxt.forecasts
    completed = replace(nf23, contact_ms=1000, score=0.72, scales=(1, 2))
    alias = replace(completed, scales=[1, 2])
    for rev in (False, True):
        preds = (nf16, nf23, completed, alias)
        clip = replace(nxt, forecasts=preds[::-1] if rev else preds)
        classified = classify_forecast_alarms(clip)
        assert sorted(classified.unique) == [16, 23] and not classified.ambiguous and not classified.incomplete
        mem = seed.model_copy(deep=True)
        tracked = mem.moves[0]
        rows = mem.advance(clip, (), fingerprint(clip), iter((23, 23)))
        assert rows == [dict(move=1, frame=23, status='refuted', score=0.72)]
        assert mem.revision == 9 and tracked.rejected == 4 and mem.moves == []

    # True ambiguity (two distinct complete targets + one incomplete sibling on F23) stays ambiguous_false_alarm.
    other_complete = replace(completed, move=None, impact_key='e' * 32, source='impact', subject=5, validated=False)
    amb_clip = replace(nxt, forecasts=(nf16, nf23, completed, other_complete))
    amb_classified = classify_forecast_alarms(amb_clip)
    assert amb_classified.ambiguous == frozenset({23}) and not amb_classified.incomplete
    mem_amb = seed.model_copy(deep=True)
    before_amb = mem_amb.model_dump()
    assert mem_amb.advance(amb_clip, (), fingerprint(amb_clip), iter((23,))) == [
        dict(frame=23, status='ambiguous_false_alarm')
    ]
    assert mem_amb.model_dump() == before_amb


def test_incomplete_alarm_preserves_readonly_guard_audit_and_quarantined_or_same_source_retry():
    seed = _seed_memory()
    nxt = _build_move_clock_clip(26, 500, seed)
    nf16, nf23 = nxt.forecasts
    trial = dict(
        frame=16, policy=1, reason='timed_guard', move=1, control='q', companion=None,
        hold_ms=120, lead_ms=100, state='finished', presses={'q': 1}, predicted_ms=840,
    )
    edges = (Edge(740, 1, 'q', True, 0, 0, 16), Edge(860, 1, 'q', False, 0, 0, None))
    pressed = replace(nxt, inputs=edges, trials=(trial,))
    digest = fingerprint(pressed)

    baseline = seed.model_copy(deep=True).advance(pressed, (), digest, ())
    assert len(baseline) == 1 and baseline[0]['status'] == 'guard_audit' and baseline[0]['press_ms'] == 740

    mem = seed.model_copy(deep=True)
    before = mem.model_dump()
    rows = mem.advance(pressed, (), digest, iter((23,)))
    assert rows[0] == dict(frame=23, status='incomplete_false_alarm')
    assert [r for r in rows if r['status'] == 'guard_audit'] == baseline
    assert mem.model_dump() == before and not mem.moves[0].exposures

    # Same-source-clip F16 + incomplete F23 must not commit either; retry with valid positive strike still works.
    same_src = replace(nxt, forecasts=(replace(nf16, source=f'{fingerprint(nxt)}:motion:1:2'), nf23))
    same_digest = fingerprint(same_src)
    mem_src = seed.model_copy(deep=True)
    before_src = mem_src.model_dump()
    rows_src = mem_src.advance(same_src, (), same_digest, iter((23, 16)))
    assert rows_src == [dict(frame=23, status='incomplete_false_alarm')]
    assert mem_src.model_dump() == before_src

    # Incomplete F23 + quarantined hit (ambiguous_prior_loss) keeps full diagnostics and retryability.
    loss_samples = tuple(
        replace(s, loss=Loss(21, 840, 880, 0.9, 0.7)) if s.frame == 22 else s
        for s in nxt.samples
    )
    loss_clip = replace(nxt, samples=loss_samples)
    loss_digest = fingerprint(loss_clip)
    bad_hit = [NOTE.model_copy(update=dict(move=1, windup=15, contact=25, outcome='hit'))]
    mem_q = seed.model_copy(deep=True)
    before_q = mem_q.model_dump()
    rows_q = mem_q.advance(loss_clip, bad_hit, loss_digest, iter((23,)))
    assert dict(frame=23, status='incomplete_false_alarm') in rows_q
    assert any(r['status'] == 'ambiguous_prior_loss' for r in rows_q)
    assert mem_q.model_dump() == before_q
    good_hit = [NOTE.model_copy(update=dict(move=1, windup=15, contact=21, outcome='hit'))]
    ref_q = seed.model_copy(deep=True)
    expected_q = ref_q.advance(loss_clip, good_hit, loss_digest, ())
    retry_q = mem_q.advance(loss_clip, good_hit, loss_digest, ())
    assert retry_q == expected_q and mem_q.model_dump() == ref_q.model_dump()
    assert mem_q.revision == 9 and mem_q.moves[0].residuals == [0]
    assert any(r.get('contact') == 21 and r.get('move') == 1 and r.get('error_ms') == 0 for r in retry_q)
    assert mem_q.advance(loss_clip, good_hit, loss_digest, ()) == []
