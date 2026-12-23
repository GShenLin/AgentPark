"""Pure synthetic regressions for duplicate-conflict retryability, disputed losses, reverse ties, distinct subjects, and view Study ownership."""
from __future__ import annotations

from dataclasses import replace
from itertools import permutations

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.strike_attribution import attribute_strike_batch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, Strike
from src.computer_use.realtime.phase_match import NamedView, Study, View
from src.computer_use.realtime.replay_kernel import fit, propose_timing
from src.computer_use.realtime.resource_signal import ResourceHistory
from src.computer_use.realtime.subject_tracks import Subject
from src.computer_use.realtime.trajectory import Motion

_PLAN = GuardPlan(control='q', companion='e', hold_ms=130, earliest_ms=210, latest_ms=10)


def _seed_move(move_id: int, source: str = 'prior_clip:track:1:1') -> Move:
    view = NamedView(
        subject=1, anchor=1, lead_ms=118, span_ms=120, poses='15' * 600,
        threshold=0.28, margin=0.15, source=source, verified=False,
    )
    return Move(
        number=move_id, name=f'move_{move_id}', prefixes=[], views=[view],
        residuals=[99, 51], recent_outcomes=[True, True, False, False, False], rejected=3,
    )


def _strike(move: int | None, windup: int, contact: int, *, outcome: str = 'hit', clear: bool = True) -> Strike:
    return Strike(
        move=move, name='synthetic_move', windup=windup, contact=contact,
        box=dict(left=250, top=100, right=780, bottom=890),
        outcome=outcome, evidence='synthetic verification', clear=clear,
    )


def _scene_clip(
    *,
    loss_frames: tuple[int, ...] = (18,),
    press_ms: int = 1575,
    forecast_frame: int = 10,
    forecast_contact_ms: int = 1600,
    with_studies: bool = False,
) -> Clip:
    rng = np.random.default_rng(100)
    history = ResourceHistory(0.06)
    loss_set = sorted(set(loss_frames))
    samples = []
    for i in range(1, 34):
        img = rng.integers(0, 255, (112, 192, 3), dtype=np.uint8)
        jpeg = cv2.imencode('.jpg', img)[1].tobytes()
        level = round(0.9 - 0.2 * sum(1 for lf in loss_set if lf <= i), 3)
        loss = history.observe(i, 1000 + i * 30, level)
        samples.append(Sample(i, 1000 + i * 30, 3, jpeg, level, loss, Motion((0.0, 0.0, 1.0), ()), 1))

    trial = dict(
        frame=forecast_frame, policy=3, reason='timed_guard', move=83,
        control='q', companion='e', hold_ms=130, lead_ms=40,
        state='finished', presses={'q': 1, 'e': 1},
    )
    forecast = Forecast(
        83, forecast_frame, 1000 + forecast_frame * 30, forecast_contact_ms,
        0.7, 1.0, False, 'prior_clip:track:1:1', subject=41,
    )
    edges = tuple(
        Edge(ms, 3, key, down, 0, 0, forecast_frame if down else None, False, 'reflex:timed_guard')
        for ms, key, down in (
            (press_ms - 5, 'e', True), (press_ms, 'q', True),
            (press_ms + 130, 'q', False), (press_ms + 132, 'e', False),
        )
    )
    clip = Clip(tuple(samples), edges, (), (trial,), forecasts=(forecast,))
    if with_studies:
        resp = ResponseWindow.model_validate(_PLAN.model_dump(include=set(ResponseWindow.model_fields)))
        studies = []
        for loss in clip.discrete_losses:
            ev = ImpactEvidence(key=f'{loss.frame:032x}', response=resp, before=loss.before, after=loss.after, reaction_ms=18)
            view = View(subject=1, anchor=9, lead_ms=loss.at_ms - 1270, span_ms=120, poses='12' * 600, threshold=0.3, margin=0.05)
            prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [view.model_dump()]))
            studies.append(Study(frame=loss.frame, at_ms=loss.at_ms, tested=1, passes=1, candidates=[view], timing=prop))
        clip = replace(clip, studies=tuple(studies))
    return clip


def _run_engine(clip: Clip, notes: list[Strike], *, alarms: tuple[int, ...] = (), digest: str = 'synth'):
    moves = {83: _seed_move(83), 91: _seed_move(91, 'other:track:1:1')}
    engine = MotorMemory(moves=list(moves.values()), serial=91)
    before = engine.model_dump()
    rows = engine.advance(clip, list(notes), digest, false_alarms=alarms)
    return engine, moves, rows, before


def test_duplicate_group_conflicts_and_pure_contradictions_stay_retryable_while_mixed_clean_proceeds():
    clean = _scene_clip(loss_frames=())
    valid = _strike(83, 10, 20, outcome='perfect')

    # Pure contradictions (even with copy / unknown / unclear / duplicate study / opposite-only) never burn reviewed.
    for extra in ([], [valid.model_copy()], [_strike(999, 10, 20)], [_strike(83, 10, 20, outcome='perfect', clear=False)]):
        engine, moves, _, before = _run_engine(clean, [valid, *extra], alarms=(10,))
        assert engine.model_dump() == before
        retry_rows = engine.advance(clean, [valid], 'synth', false_alarms=())
        assert retry_rows and [(t.result, t.actual_ms) for t in moves[83].trials] == [('perfect', 25)]

    studied = _scene_clip(loss_frames=(18,), with_studies=True)
    primary = _strike(83, 10, 18, outcome='hit')
    engine_s, moves_s, _, before_s = _run_engine(studied, [primary, primary.model_copy()], alarms=(10,))
    assert engine_s.model_dump() == before_s and moves_s[83].timing_experiments == []
    assert engine_s.advance(studied, [primary], 'synth', false_alarms=())

    engine_opp, moves_opp, _, before_opp = _run_engine(clean, [valid, _strike(83, 10, 20, outcome='hit')])
    assert engine_opp.model_dump() == before_opp
    assert engine_opp.advance(clean, [valid], 'synth', false_alarms=()) and moves_opp[83].trials

    # Mixed clip: conflicted duplicate group for 83 is quarantined; independent 91 still learns cleanly.
    _, moves_mix, _, _ = _run_engine(clean, [valid, valid.model_copy(), _strike(91, 17, 28)], alarms=(10,))
    assert len(moves_mix[83].prefixes) == 0 and moves_mix[83].trials == [] and moves_mix[83].residuals == [99, 51]
    assert len(moves_mix[91].prefixes) == 1

    # Equivalent clean duplicates learn exactly once.
    _, moves_eq, _, _ = _run_engine(clean, [valid, valid.model_copy()])
    assert [(t.result, t.actual_ms) for t in moves_eq[83].trials] == [('perfect', 25)]
    assert moves_eq[83].residuals == [99, 51, 0]


def test_disputed_same_contact_loss_cannot_leak_to_neighbor_across_all_permutations():
    studied = _scene_clip(loss_frames=(18,), with_studies=True)
    a, b, c = _strike(91, 10, 18, outcome='hit'), _strike(91, 10, 18, outcome='perfect'), _strike(83, 11, 20, outcome='hit')

    for perm in permutations([a, b, c]):
        frames = {s.frame: s for s in studied.samples}
        batch = attribute_strike_batch(studied, frames, list(perm), known_moves={83: _seed_move(83), 91: _seed_move(91)})
        assert 18 in batch.contested_losses and 18 not in batch.claimed_losses.values()
        _, moves, rows, _ = _run_engine(studied, list(perm))
        assert moves[83].trials == [] and moves[83].exposures == [] and moves[83].residuals == [99, 51]
        assert moves[83].timing_experiments == [] and moves[83].experiment(_PLAN) == 60
        assert next(r for r in rows if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'

    # Counter-example 1: f20 has its own independent exact loss & Study -> 83 keeps +25ms hit, residual 0, Study 20.
    separate = _scene_clip(loss_frames=(18, 20), with_studies=True)
    _, moves_sep, _, _ = _run_engine(separate, [a, b, c])
    assert [(t.result, t.actual_ms) for t in moves_sep[83].trials] == [('hit', 25)]
    assert [int(e.key, 16) for e in moves_sep[83].timing_experiments] == [20]
    assert moves_sep[83].residuals == [99, 51, 0]

    # Counter-example 2: unrelated later strike at f27 -> unaffected by disputed f18.
    later_f = replace(studied.forecasts[0], frame=19, ms=1570, contact_ms=1810)
    later_clip = replace(studied, inputs=(), trials=(), forecasts=(later_f,))
    _, moves_lat, _, _ = _run_engine(later_clip, [a, b, _strike(83, 19, 27)])
    assert moves_lat[83].residuals == [99, 51, 0] and moves_lat[83].timing_experiments == []


def test_reverse_forecast_tie_and_simultaneous_distinct_subject_exclusion():
    # 1) 1 strike tied on 2 forecasts (same contact_err=120 and windup_err=120) -> contested in both orders; no exposure!
    pair = _scene_clip(loss_frames=(18,), press_ms=1380)
    first = replace(pair.forecasts[0], frame=7, ms=1210, validated=True, contact_ms=1420)
    second = replace(first, frame=15, ms=1450, contact_ms=1660)
    pair = replace(
        pair,
        inputs=tuple(replace(e, prediction_frame=7 if e.down else None) for e in pair.inputs),
        trials=(dict(pair.trials[0], frame=7, predicted_ms=1420),),
    )
    hit = _strike(83, 11, 18)
    for forecasts in ((first, second), (second, first)):
        _, moves_t, rows_t, _ = _run_engine(replace(pair, forecasts=forecasts), [hit])
        assert moves_t[83].trials == [] and moves_t[83].exposures == [] and moves_t[83].residuals == [99, 51]
        assert next(r for r in rows_t if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'

    # Single forecast & anonymous controls stay intact.
    _, moves_one, _, _ = _run_engine(replace(pair, forecasts=(first,)), [hit])
    assert [(t.result, t.actual_ms) for t in moves_one[83].trials] == [('hit', 160)]
    assert [(e.actual_ms, e.same_move) for e in moves_one[83].exposures] == [(160, True)]

    _, moves_anon, _, _ = _run_engine(replace(pair, forecasts=(first,)), [_strike(None, 11, 18)])
    assert [(e.actual_ms, e.same_move) for e in moves_anon[83].exposures] == [(160, False)]

    # 2) Simultaneous distinct subjects: subject 1 in note.box, subject 41 outside note.box, both tracked at f.frame.
    target = Subject(1, 0.4, 0.5, 400, 0.2, 0.0, 1.0, 'moving', bytes(200))
    other = replace(target, number=41, x=0.9)
    for note, base in (
        (_strike(83, 10, 20, outcome='perfect'), _scene_clip(loss_frames=())),
        (_strike(83, 10, 18, outcome='hit'), _scene_clip(loss_frames=(18,), press_ms=1515)),
    ):
        for subj in (1, 41):
            f = replace(base.forecasts[0], subject=subj, contact_ms=1000 + 30 * note.contact)
            scene = replace(
                base,
                samples=tuple(replace(s, subjects=(target, other)) for s in base.samples),
                forecasts=(f,),
            )
            _, moves_no_alarm, _, _ = _run_engine(scene, [note], alarms=())
            engine_al, moves_al, rows_al, before_al = _run_engine(scene, [note], alarms=(10,))
            if subj == 41:
                assert moves_no_alarm[83].trials == [] and not any(e.same_move for e in moves_no_alarm[83].exposures)
                assert moves_no_alarm[83].residuals == [99, 51]
                assert any(r.get('status') == 'refuted' for r in rows_al)
                assert moves_al[83].trials == [] and not any(e.same_move for e in moves_al[83].exposures)
            else:
                assert [(t.result, t.actual_ms) for t in moves_no_alarm[83].trials] == [(note.outcome, 25)]
                assert engine_al.model_dump() == before_al

    # Re-ID counter-example: if subject 1 is NOT simultaneously tracked at f.frame (only subject 41 is),
    # do NOT reject purely on different IDs.
    reid_base = _scene_clip(loss_frames=())
    reid_samples = tuple(
        replace(s, subjects=(target,) if s.frame != 10 else (other,))
        for s in reid_base.samples
    )
    reid_f = replace(reid_base.forecasts[0], subject=41, contact_ms=1600)
    _, moves_reid, _, _ = _run_engine(
        replace(reid_base, samples=reid_samples, forecasts=(reid_f,)),
        [_strike(83, 10, 20, outcome='perfect')],
    )
    assert [(t.result, t.actual_ms) for t in moves_reid[83].trials] == [('perfect', 25)]


def test_learn_view_never_reuses_neighbor_or_unowned_study_on_real_replay_kernel_fit():
    def tracked_clip(*, loss_frames: tuple[int, ...] = (18,)) -> Clip:
        base = _scene_clip(loss_frames=loss_frames)
        rng = np.random.default_rng(5)

        def mk_subj(s: Sample) -> Subject:
            img = rng.integers(0, 256, size=200, dtype=np.uint8)
            return Subject(1, 0.35 + s.frame / 120, 0.5, (s.frame - 1) * 30, 0.3, 0.1, 1.0, 'moving', img.tobytes())

        return replace(
            base,
            samples=tuple(replace(s, subjects=(mk_subj(s),)) for s in base.samples),
            trials=(), inputs=(), forecasts=(),
        )

    def fit_study(clip: Clip, frame: int, earliest: int) -> Study:
        at = next(s.ms for s in clip.samples if s.frame == frame)
        return Study.model_validate(fit(dict(
            frame=frame, at_ms=at,
            samples=[[s.ms, s.frame, [[g.number, g.views.hex()] for g in s.subjects]] for s in clip.samples if s.ms < at],
        ), earliest=earliest))

    def view_sources(clip: Clip, notes: list[Strike]) -> dict[int, list[tuple[str, int]]]:
        _, moves, _, _ = _run_engine(clip, notes, digest='tracked')
        return {num: [(v.source, v.lead_ms) for v in m.views if v.source.startswith('tracked:')] for num, m in moves.items()}

    single = tracked_clip(loss_frames=(18,))
    s18 = fit_study(single, 18, 0)
    s20 = fit_study(single, 20, 1210)

    for outcome_label in ('hit', 'perfect'):
        notes = [_strike(91, 10, 18, outcome='hit'), _strike(83, 11, 20, outcome=outcome_label)]
        control = view_sources(single, notes)
        assert control[83] and control[91] and control[83] != control[91]
        assert view_sources(replace(single, studies=(s18,)), notes) == control
        assert view_sources(replace(single, studies=(s18,)), notes[::-1]) == control

    # Dual loss with delayed second Study (only s18 arrived) must match both-studies and no-study control.
    dual = tracked_clip(loss_frames=(18, 20))
    dual_notes = [_strike(91, 10, 18, outcome='hit'), _strike(83, 11, 20, outcome='hit')]
    hit_control = view_sources(single, dual_notes)
    assert view_sources(replace(dual, studies=(s18,)), dual_notes) == hit_control
    assert view_sources(replace(dual, studies=(s18, s20)), dual_notes) == hit_control
