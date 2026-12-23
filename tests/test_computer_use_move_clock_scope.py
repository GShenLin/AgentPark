"""Targeted MoveClock tests for pre-correlation candidate eligibility gating and parity."""
from __future__ import annotations

from dataclasses import replace

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording import Clip, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.realtime.move_clock import Move, MoveClock, Prefix, Strike
from src.computer_use.realtime.prefix_match import feature, locate, motion_support, sequence


def _synthetic_clip(seed: int = 42, *, n_frames: int = 7) -> tuple[list[np.ndarray], np.ndarray]:
    rng = np.random.default_rng(seed)
    base = rng.integers(40, 210, (112, 192, 3), dtype=np.uint8)
    frames = []
    for i in range(n_frames):
        frame = base.copy()
        if i <= 4:
            frame[20:92, 40:152] = rng.integers(20, 235, (72, 112, 3), dtype=np.uint8)
        frames.append(frame)
    view = sequence([(i * 60, feature(frames[i])) for i in range(5)], 1.0)
    assert view is not None
    return frames, view


def _strong_prefix(view: np.ndarray, *, verified: bool = True, source: str = 'clip:motion:strong:1:5') -> Prefix:
    patch = view[4:22, 10:34].copy()
    found = locate(view, patch, 0.25)
    assert found is not None and motion_support(found[3], patch) >= 0.25
    return Prefix(source=source, width=24, height=18, lead_ms=480, threshold=0.25, verified=verified, features=patch.tobytes().hex())


def _weak_local_prefix(view: np.ndarray, *, source: str = 'clip:motion:weak:1:5', verified: bool = False) -> Prefix:
    patch = view[4:22, 10:34].copy().astype(np.float32)
    rng = np.random.default_rng(19)
    tmpl = patch.copy()
    tmpl[:, :, 0] = 0.25 * patch[:, :, 0] + 0.75 * patch[:, :, 1] + rng.normal(0, 35.0, patch.shape[:2])
    tmpl[:, :, 1] = patch[:, :, 1] + rng.normal(0, 35.0, patch.shape[:2])
    tmpl[:, :, 2] = patch[:, :, 2] + rng.normal(0, 35.0, patch.shape[:2])
    tmpl = np.clip(tmpl, 0, 255).astype(np.uint8)
    tmpl[:, :, 3] = np.clip(128.0 + 1.5 * (tmpl[:, :, 2].astype(np.float32) - tmpl[:, :, 0].astype(np.float32)), 0, 255).astype(np.uint8)
    found = locate(view, tmpl, 0.125)
    assert found is not None and 0.08 <= float(motion_support(found[3], tmpl)) < 0.15
    return Prefix(source=source, width=tmpl.shape[1], height=tmpl.shape[0], lead_ms=480, threshold=0.125, verified=verified, features=tmpl.tobytes().hex())


def _unordered_prefix(view: np.ndarray, *, source: str = 'clip:motion:unordered:1:5') -> Prefix:
    patch = view[4:22, 10:34].copy()
    swapped = patch.copy()
    swapped[:, :, 0], swapped[:, :, 1] = patch[:, :, 1], patch[:, :, 0]
    found = locate(view, swapped, 0.2)
    assert found is not None and motion_support(found[3], swapped) == 0.0
    return Prefix(source=source, width=24, height=18, lead_ms=480, threshold=0.2, verified=False, features=swapped.tobytes().hex())


def _distractor(rng: np.random.Generator, h: int, w: int, source: str, *, verified: bool = False) -> Prefix:
    arr = rng.integers(0, 255, (h, w, 4), dtype=np.uint8)
    return Prefix(source=source, width=w, height=h, lead_ms=360, threshold=0.95, verified=verified, features=arr.tobytes().hex())


def _make_move(number: int, prefixes: list[Prefix], *, validated: bool) -> Move:
    return Move(
        number=number,
        name=f'move_{number}',
        prefixes=prefixes,
        residuals=[-40] if validated else [],
        recent_outcomes=[True] if validated else [],
    )


def _run_clock(clock: MoveClock, frames: list[np.ndarray], *, start_ms: int = 1000, segment: int = 1, subjects=()):
    return [
        fc for idx, bgr in enumerate(frames)
        if (fc := clock.observe(100 + idx, start_ms + idx * 60, segment, bgr, subjects, ())) is not None
    ]


def test_move_clock_mixed_eligibility_reordering_and_reduced_kernel_width():
    frames, view = _synthetic_clip(seed=64)
    rng = np.random.default_rng(64)
    valid_prefix = _strong_prefix(view, source='valid:1:5', verified=True)
    unverified_on_valid = _strong_prefix(view, source='unverified_on_valid:1:5', verified=False)
    unvalidated_prefix = _strong_prefix(view, source='unvalidated:1:5', verified=True)
    distractors = [_distractor(rng, 18 if i % 2 else 10, 24 if i % 2 else 14, f'dist:{i}') for i in range(12)]

    for placement in ('first', 'middle', 'last'):
        m_valid = _make_move(1, [valid_prefix, unverified_on_valid], validated=True)
        m_unval = _make_move(2, [unvalidated_prefix], validated=False)
        m_dist = [_make_move(10 + i, [p], validated=False) for i, p in enumerate(distractors)]
        if placement == 'first':
            moves = [m_valid, m_unval, *m_dist]
        elif placement == 'middle':
            moves = [*m_dist[:6], m_valid, m_unval, *m_dist[6:]]
        else:
            moves = [*m_dist, m_unval, m_valid]

        clock = MoveClock(moves)
        widths_seen: list[int] = []
        orig_correlate = clock.bank._correlate

        def record_correlate(v, k_t, groups, inv):
            widths_seen.append(int(k_t.shape[2]))
            return orig_correlate(v, k_t, groups, inv)

        clock.bank._correlate = record_correlate
        clock.segment = 1
        clock.next_probe = 5000  # inside probe window: ONLY valid_prefix (1 of 15) is eligible!

        hits = _run_clock(clock, frames[:6], start_ms=1000)
        assert len(hits) == 1, placement
        hit = hits[0]
        assert hit.move == 1 and hit.validated is True and hit.source == 'valid:1:5'
        assert widths_seen and set(widths_seen) == {1}, (placement, widths_seen)
        assert clock.appearance['skipped_probe_window'] == clock.appearance['not_evaluated'] > 0
        assert clock.appearance['skipped_cooldown'] == 0
        assert clock.appearance['without_local_support'] == 0
        # Frame 6: move 1 is now on cooldown too => 0 eligible templates, bank search skipped completely!
        before_calls = len(widths_seen)
        assert clock.observe(106, 1000 + 6 * 60, 1, frames[6], (), ()) is None
        assert len(widths_seen) == before_calls
        assert clock.appearance['skipped_cooldown'] == 2
        assert clock.appearance['skipped_searches'] == 1
        assert clock.appearance['not_evaluated'] == (
            clock.appearance['skipped_cooldown'] + clock.appearance['skipped_probe_window']
        )


def test_move_clock_cooldown_and_probe_boundaries_and_resets():
    frames, view = _synthetic_clip(seed=88)
    valid_prefix = _strong_prefix(view, source='valid:boundary', verified=True)
    unval_prefix = _strong_prefix(view, source='unval:boundary', verified=False)
    peak_ms = 1000 + 240

    # 1. Per-move cooldown boundary: ms == cooldown[m] excluded, ms == cooldown[m] + 1 eligible.
    for boundary_offset, expect_hit in ((0, False), (-1, True)):
        clock = MoveClock([_make_move(1, [valid_prefix], validated=True)])
        clock.segment = 1
        clock.cooldown[1] = peak_ms + boundary_offset
        hits = _run_clock(clock, frames, start_ms=1000)
        assert bool(hits) is expect_hit, (boundary_offset, hits)
        if not expect_hit:
            assert clock.appearance['skipped_cooldown'] > 0
            assert clock.appearance['skipped_searches'] > 0
            assert clock.appearance['ordered'] == 0

    # 2. Global next_probe boundary for unvalidated template: ms == next_probe - 1 excluded, ms == next_probe eligible.
    for probe_offset, expect_hit in ((1, False), (0, True)):
        clock = MoveClock([_make_move(2, [unval_prefix], validated=False)])
        clock.segment = 1
        clock.next_probe = peak_ms + probe_offset
        hits = _run_clock(clock, frames, start_ms=1000)
        assert bool(hits) is expect_hit, (probe_offset, hits)
        if not expect_hit:
            assert clock.appearance['skipped_probe_window'] > 0
            assert clock.appearance['ordered'] == 0

    # 3. Segment change and time-gap reset clear cooldown & next_probe and restore full eligibility.
    for reset_mode in ('segment', 'gap'):
        clock = MoveClock([_make_move(2, [unval_prefix], validated=False)])
        clock.segment = 1
        clock.next_probe = 999999
        clock.cooldown[2] = 999999
        clock.observe(1, 500, 1, frames[0])
        assert clock.next_probe == 999999 and clock.cooldown[2] == 999999
        hits = _run_clock(
            clock,
            frames[:6],
            start_ms=1000 if reset_mode == 'gap' else 540,
            segment=2 if reset_mode == 'segment' else 1,
        )
        assert len(hits) == 1 and hits[0].move == 2
        assert 'skipped_probe_window' not in clock.appearance
        assert 'skipped_cooldown' not in clock.appearance
        assert 'not_evaluated' not in clock.appearance

    # 4. reset_pending() keeps cooldown & next_probe active.
    clock = MoveClock([_make_move(2, [unval_prefix], validated=False)])
    clock.segment = 1
    clock.next_probe = 999999
    clock.reset_pending()
    assert _run_clock(clock, frames, start_ms=1000) == []
    assert clock.appearance['skipped_probe_window'] > 0


def test_move_clock_empty_eligible_still_confirms_pending_peak_and_skips_bank():
    frames, view = _synthetic_clip(seed=91)
    unval_prefix = _strong_prefix(view, source='unval:pending', verified=False)
    clock = MoveClock([_make_move(3, [unval_prefix], validated=False)])

    for idx in range(5):
        assert clock.observe(100 + idx, 1000 + idx * 60, 1, frames[idx]) is None
    assert 3 in clock.peaks

    bank_called = False
    orig_proposals = clock.bank.proposals

    def spy_proposals(*args, **kwargs):
        nonlocal bank_called
        bank_called = True
        return orig_proposals(*args, **kwargs)

    clock.bank.proposals = spy_proposals
    clock.next_probe = 5000
    confirmed = clock.observe(105, 1300, 1, frames[5])
    assert confirmed is not None and confirmed.move == 3 and confirmed.frame == 105
    assert bank_called is False
    assert clock.appearance['skipped_searches'] == 1
    assert clock.appearance['skipped_probe_window'] == 1


def test_move_clock_ties_all_eligible_and_non_cooldown_full_path_match_reference():
    frames, view = _synthetic_clip(seed=105)
    p_first = _strong_prefix(view, source='same:first', verified=True)
    p_second = _strong_prefix(view, source='same:second', verified=True)
    skip_keys = {'not_evaluated', 'skipped_cooldown', 'skipped_probe_window', 'skipped_searches'}

    # 1. Two identical-score prefixes on the same move: template order tie-break preserved, no skip keys before fire.
    clock_tie_same = MoveClock([_make_move(5, [p_first, p_second], validated=True)])
    hits_full = _run_clock(clock_tie_same, frames[:6], start_ms=1000)
    assert len(hits_full) == 1 and hits_full[0].source == 'same:first'
    assert not (skip_keys & set(clock_tie_same.appearance))
    # Immediately after confirmation, frame 6 enters move 5 cooldown and skips the entire bank search.
    assert clock_tie_same.observe(106, 1000 + 6 * 60, 1, frames[6], (), ()) is None
    assert clock_tie_same.appearance['skipped_cooldown'] == 2
    assert clock_tie_same.appearance['skipped_searches'] == 1

    # 2. All-eligible validated bank under next_probe runs full path identically.
    clock_all_valid = MoveClock([_make_move(5, [p_first, p_second], validated=True)])
    clock_all_valid.segment = 1
    clock_all_valid.next_probe = 5000
    hits_all_valid = _run_clock(clock_all_valid, frames[:6], start_ms=1000)
    assert hits_all_valid == hits_full
    assert not (skip_keys & set(clock_all_valid.appearance))

    # 3. Two identical-score moves: both eligible => ambiguous tie suppressed (< 0.04).
    clock_both = MoveClock([_make_move(1, [p_first], validated=True), _make_move(2, [p_second], validated=True)])
    assert _run_clock(clock_both, frames, start_ms=1000) == []

    # 4. Same two moves, move 1 on cooldown => only move 2 eligible and fires cleanly.
    clock_one = MoveClock([_make_move(1, [p_first], validated=True), _make_move(2, [p_second], validated=True)])
    clock_one.segment = 1
    clock_one.cooldown[1] = 5000
    hits_one = _run_clock(clock_one, frames, start_ms=1000)
    assert len(hits_one) == 1 and hits_one[0].move == 2 and hits_one[0].source == 'same:second'
    assert clock_one.appearance['skipped_cooldown'] > 0
    assert clock_one.appearance['not_evaluated'] == clock_one.appearance['skipped_cooldown']


def test_move_clock_uncomputed_vs_failed_local_support_diagnostics():
    frames, view = _synthetic_clip(seed=42)
    weak = _weak_local_prefix(view, source='weak:unval', verified=False)
    unordered = _unordered_prefix(view, source='unordered:unval')
    valid_other = _distractor(np.random.default_rng(121), 10, 14, 'valid:dist', verified=True)
    moves = [_make_move(1, [valid_other], validated=True), _make_move(2, [weak], validated=False), _make_move(3, [unordered], validated=False)]

    clock_window = MoveClock(moves)
    clock_window.segment = 1
    clock_window.next_probe = 5000
    assert _run_clock(clock_window, frames, start_ms=1000, subjects=()) == []
    assert clock_window.appearance['skipped_probe_window'] == clock_window.appearance['not_evaluated'] > 0
    assert clock_window.appearance['without_local_support'] == 0
    assert clock_window.appearance['unordered'] == 0
    assert clock_window.appearance['ordered'] == 0

    clock_open = MoveClock(moves)
    assert _run_clock(clock_open, frames, start_ms=1000, subjects=()) == []
    assert clock_open.appearance['without_local_support'] >= 1
    assert clock_open.appearance['unordered'] >= 1
    assert 'skipped_probe_window' not in clock_open.appearance
    assert 'not_evaluated' not in clock_open.appearance


def test_move_clock_calibration_parity_with_unfiltered_reference():
    note = Strike(
        move=None, name='swing', windup=15, contact=21,
        box=dict(left=250, top=200, right=750, bottom=800),
        clear=True, outcome='unknown', evidence='visible tool crosses target',
    )

    def make_clip(shift: int = 0) -> Clip:
        rng = np.random.default_rng(29)
        samples = []
        for i in range(40):
            frame = rng.integers(0, 20, (112, 192, 3), dtype=np.uint8)
            if 9 <= i <= 15:
                frame[22:90, 48 + shift:144 + shift] = rng.integers(10, 250, (68, 96, 3), dtype=np.uint8)
            samples.append(Sample(i, i * 40, 1, cv2.imencode('.jpg', frame)[1].tobytes(), None, None, None, 0))
        return Clip(tuple(samples), (), (), ())

    train_clip, test_clip = make_clip(0), make_clip(8)
    seed_motor = MotorMemory()
    assert seed_motor.advance(train_clip, [note], fingerprint(train_clip))[0]['status'] == 'shadow'
    learned_prefix = seed_motor.moves[0].prefixes[0]
    rng = np.random.default_rng(313)
    rival_move = _make_move(2, [learned_prefix.model_copy(update={'source': 'rival:competing'})], validated=False)
    dist_unval = _make_move(3, [_distractor(rng, 10, 14, 'dist:unval')], validated=False)
    dist_valid = _make_move(4, [_distractor(rng, 12, 16, 'dist:valid', verified=True)], validated=True)

    # Prove the competing excluded move genuinely hits and interferes when NOT excluded.
    open_clock = MoveClock([seed_motor.moves[0].model_copy(deep=True), rival_move, dist_unval, dist_valid])
    open_hits = tuple(f for s in test_clip.samples if (f := open_clock.observe(s.frame, s.ms, s.segment, s.decode())))
    assert all(f.move != 1 for f in open_hits)  # tie with identical-score rival suppresses move 1

    def run_case(mode: str):
        motor = MotorMemory()
        assert motor.advance(train_clip, [note], fingerprint(train_clip))[0]['status'] == 'shadow'
        moves = [motor.moves[0], rival_move.model_copy(deep=True), dist_unval.model_copy(deep=True), dist_valid.model_copy(deep=True)]
        clock = MoveClock(moves)
        clock.segment = test_clip.samples[0].segment
        clock.cooldown[2] = 5000  # exclude competing rival so move 1 calibrates under 0 < k < N

        widths: list[tuple[int, int]] = []
        orig_correlate = clock.bank._correlate

        def spy_correlate(views, k_t, groups, inv):
            widths.append((len(clock.bank.templates), int(k_t.shape[2])))
            return orig_correlate(views, k_t, groups, inv)

        clock.bank._correlate = spy_correlate
        rival_raw_hits = 0
        current_ms = [0]
        if mode == 'reference_full':
            orig_proposals = clock.bank.proposals

            def ref_proposals(views, counts, candidates=None):
                nonlocal rival_raw_hits
                for item in orig_proposals(views, counts, candidates=None):
                    number, valid, _, _ = clock.templates[item[1]]
                    if number == 2:
                        rival_raw_hits += 1
                    if clock.cooldown.get(number, -1) >= current_ms[0] or (not valid and current_ms[0] < clock.next_probe):
                        continue
                    yield item

            clock.bank.proposals = ref_proposals

        forecasts = []
        for s in test_clip.samples:
            current_ms[0] = s.ms
            fc = clock.observe(s.frame, s.ms, s.segment, s.decode())
            if fc is not None:
                forecasts.append(fc)
        forecasts = tuple(forecasts)
        calibrated_clip = replace(test_clip, forecasts=forecasts)
        changed = motor.advance(calibrated_clip, [note.model_copy(update=dict(move=1))], fingerprint(calibrated_clip))
        m1 = motor.moves[0]
        return forecasts, changed, m1.validated, list(m1.residuals), list(m1.recent_outcomes), clock.next_probe, dict(clock.cooldown), widths, rival_raw_hits

    scoped = run_case('scoped')
    ref = run_case('reference_full')
    # Exact parity on forecasts, calibration rows, validated flag, residuals, outcomes, next_probe, and cooldown.
    assert scoped[:7] == ref[:7]
    assert len(scoped[0]) == 1 and scoped[0][0].move == 1
    assert scoped[1][0]['status'] == 'calibrated' and scoped[2] is True
    # Scoped path genuinely exercised partial 0 < k < N widths (3/4 before firing, 1/4 during next_probe), never 4/4.
    scoped_widths = set(scoped[7])
    assert (4, 3) in scoped_widths and (4, 1) in scoped_widths and (4, 4) not in scoped_widths
    # Reference ran full 4/4 bank and confirmed the excluded rival genuinely matched raw proposals.
    assert set(ref[7]) == {(4, 4)} and ref[8] >= 1
