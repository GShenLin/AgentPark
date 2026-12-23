"""Targeted PrefixBank tests for candidate-scoped search, proposals, and diagnostics."""
from __future__ import annotations

from collections import Counter

import numpy as np
import pytest

from src.computer_use.realtime import move_clock as mc
from src.computer_use.realtime.move_clock import Forecast, Move, MoveClock, Prefix
from src.computer_use.realtime.prefix_bank import PrefixBank
from src.computer_use.realtime.prefix_match import GRID, TEMPOS, feature, locate, motion_support, sequence, sequence_samples


def _synthetic_view(seed: int = 51) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(40, 210, (112, 192, 3), dtype=np.uint8)
    frames = []
    for i in range(5):
        frame = base.copy()
        frame[20:92, 40:152] = rng.integers(20, 235, (72, 112, 3), dtype=np.uint8)
        frames.append(frame)
    view = sequence([(i * 60, feature(frames[i])) for i in range(5)], 1.0)
    assert view is not None
    return view


def _distractor(rng: np.random.Generator, h: int, w: int, source: str) -> Prefix:
    arr = rng.integers(0, 255, (h, w, 4), dtype=np.uint8)
    return Prefix(source=source, width=w, height=h, lead_ms=360, threshold=0.95, features=arr.tobytes().hex())


def test_prefix_bank_candidates_empty_full_mixed_reordered_duplicates_and_validation():
    rng = np.random.default_rng(77)
    width, height = GRID
    views = []
    for idx in range(3):
        view = rng.integers(20, 235, (height, width, 4), dtype=np.uint8)
        view[:, :, 3] = np.where(rng.random((height, width)) > 0.5, 225, 30).astype(np.uint8)
        view[:, :, 0] = np.clip(view[:, :, 0].astype(np.int16) - 12 * idx, 0, 255).astype(np.uint8)
        views.append(view)

    # Empty bank edge cases.
    empty_bank = PrefixBank([])
    assert empty_bank.search(views, candidates=()).shape == (len(views), 0)
    counts_empty = Counter()
    assert list(empty_bank.proposals(views, counts_empty, candidates=())) == []
    assert dict(counts_empty) == {}
    with pytest.raises(IndexError):
        empty_bank.search(views, candidates=[0])

    # Interleaved shapes with planted hits at indices 1, 4, 7.
    templates: list[Prefix] = []
    planted = {1: (0, 2, 5, 10, 14), 4: (1, 10, 20, 12, 16), 7: (2, 16, 30, 10, 14)}
    shapes = [(10, 14), (10, 14), (8, 12), (12, 16), (12, 16), (6, 8), (10, 14), (10, 14), (8, 12)]
    for idx, (h, w) in enumerate(shapes):
        if idx in planted:
            v_idx, y, x, ph, pw = planted[idx]
            patch = views[v_idx][y:y + ph, x:x + pw].copy()
            templates.append(Prefix(source=f'p{idx}', width=pw, height=ph, lead_ms=240, threshold=0.95, features=patch.tobytes().hex()))
        else:
            templates.append(_distractor(rng, h, w, f'd{idx}'))

    bank = PrefixBank(templates)
    full_scores = bank.search(views)
    full_counts = Counter()
    full_proposals = list(bank.proposals(views, full_counts))

    # Full candidate list matches default path exactly with no not_evaluated counter.
    all_scores = bank.search(views, candidates=range(len(templates)))
    np.testing.assert_array_equal(all_scores, full_scores)
    all_counts = Counter()
    assert list(bank.proposals(views, all_counts, candidates=range(len(templates)))) == full_proposals
    assert all_counts == full_counts
    assert 'not_evaluated' not in all_counts

    # Empty candidates skips _correlate entirely and records not_evaluated without failure counts.
    called = 0
    orig_correlate = bank._correlate

    def spy_correlate(v, k_t, groups, inv):
        nonlocal called
        called += 1
        return orig_correlate(v, k_t, groups, inv)

    bank._correlate = spy_correlate
    assert bank.search(views, candidates=()).shape == (len(views), 0)
    empty_cand_counts = Counter()
    assert list(bank.proposals(views, empty_cand_counts, candidates=())) == []
    assert called == 0
    assert empty_cand_counts == Counter({'not_evaluated': len(templates)})

    # Empty views with subset does not correlate or mutate counts.
    assert bank.search([], candidates=[4, 1]).shape == (0, 2)
    no_view_counts = Counter()
    assert list(bank.proposals([], no_view_counts, candidates=[4, 1])) == []
    assert called == 0
    assert dict(no_view_counts) == {}

    # Reordered + duplicate candidates in search follow requested column order.
    perm = [7, 1, 4, 1, 0]
    sub_scores = bank.search(views, candidates=perm)
    np.testing.assert_allclose(sub_scores, full_scores[:, perm], atol=1e-5)
    assert called == 1

    # Reordered + duplicate candidates in proposals preserve canonical (i, j) order and never double-count.
    prop_counts = Counter()
    sub_props = list(bank.proposals(views, prop_counts, candidates=[7, 1, 7]))
    expected_sub = [p for p in full_proposals if p[1] in {1, 7}]
    assert sub_props == expected_sub
    assert prop_counts['ordered'] == len(expected_sub)
    assert prop_counts['not_evaluated'] == len(templates) - 2

    # Strict validation for invalid candidate indices.
    for bad in (-1, len(templates)):
        with pytest.raises(IndexError):
            bank.search(views, candidates=[bad])
        with pytest.raises(IndexError):
            list(bank.proposals(views, Counter(), candidates=[bad]))
    for bad in (True, 1.5, '0'):
        with pytest.raises(TypeError):
            bank.search(views, candidates=[bad])


def test_prefix_bank_diagnostics_separate_uncomputed_from_visual_failures():
    rng = np.random.default_rng(13)
    view = _synthetic_view(seed=51)
    patch = view[4:22, 10:34].copy()
    found_good = locate(view, patch, 0.25)
    assert found_good is not None and motion_support(found_good[3], patch) >= 0.25
    good = Prefix(source='good', width=24, height=18, lead_ms=480, threshold=0.25, features=patch.tobytes().hex())

    swapped = patch.copy()
    swapped[:, :, 0], swapped[:, :, 1] = patch[:, :, 1], patch[:, :, 0]
    found_unord = locate(view, swapped, 0.2)
    assert found_unord is not None and motion_support(found_unord[3], swapped) == 0.0
    unordered = Prefix(source='unordered', width=24, height=18, lead_ms=480, threshold=0.2, features=swapped.tobytes().hex())

    static_arr = rng.integers(0, 255, (8, 8, 4), dtype=np.uint8)
    low_motion_view = view.copy()
    low_motion_view[0:8, 0:8, :3] = static_arr[:, :, :3]
    low_motion_view[0:8, 0:8, 3] = np.clip(128 + (static_arr[:, :, 3].astype(np.int16) - 128) // 60, 0, 255).astype(np.uint8)
    static_tpl = Prefix(source='static', width=8, height=8, lead_ms=200, threshold=0.2, features=static_arr.tobytes().hex())

    bank = PrefixBank([good, unordered, static_tpl])

    # Restrict to only template 0 (good): excluded failing templates are uncomputed, not counted as failures.
    scoped_counts = Counter()
    scoped_hits = list(bank.proposals([low_motion_view], scoped_counts, candidates=[0]))
    assert [j for _, j, *_ in scoped_hits] == [0]
    assert scoped_counts['ordered'] == 1
    assert scoped_counts['not_evaluated'] == 2
    assert scoped_counts['unordered'] == 0
    assert scoped_counts['low_motion'] == 0

    # When failing templates ARE eligible, visual failure diagnostics fire as expected.
    full_counts = Counter()
    full_hits = list(bank.proposals([low_motion_view], full_counts))
    assert [j for _, j, *_ in full_hits] == [0]
    assert full_counts['ordered'] == 1
    assert full_counts['unordered'] >= 1
    assert full_counts['low_motion'] >= 1
    assert 'not_evaluated' not in full_counts


def test_move_clock_sequence_readiness_bounds_consistent_across_modes(monkeypatch):
    rng = np.random.default_rng(64)
    base = rng.integers(40, 210, (112, 192, 3), dtype=np.uint8)
    frames = []
    for i in range(5):
        frame = base.copy()
        frame[20:92, 40:152] = rng.integers(20, 235, (72, 112, 3), dtype=np.uint8)
        frames.append(frame)
    view = sequence([(i * 60, feature(frames[i])) for i in range(5)], 1.0)
    assert view is not None
    patch = view[4:22, 10:34].copy()
    valid_p = Prefix(source='valid:seq', width=24, height=18, lead_ms=480, threshold=0.25, verified=True, features=patch.tobytes().hex())
    unverified_p = valid_p.model_copy(update={'verified': False, 'source': 'unver:seq'})
    moves = [
        Move(number=1, name='m1', prefixes=[valid_p, unverified_p], residuals=[-40], recent_outcomes=[True]),
        Move(number=2, name='m2', prefixes=[unverified_p]),
    ]

    # Invalid triples that pass coarse span (>=145ms) yet form NO valid tempo sequence.
    for timestamps in ((1000, 1100, 1145), (47231, 47331, 47380), (1000, 1096, 1145)):
        for mode in ('all_blocked', 'partial', 'none'):
            clock = MoveClock(moves)
            clock.segment = 1
            if mode != 'none':
                clock.next_probe = 100000
            if mode == 'all_blocked':
                clock.cooldown[1] = 100000
            seq_box, prop_box = [0], [0]
            orig_seq, orig_prop = mc.sequence, clock.bank.proposals
            monkeypatch.setattr(mc, 'sequence', lambda h, t, _o=orig_seq, _b=seq_box: (_b.__setitem__(0, _b[0] + 1), _o(h, t))[1])
            clock.bank.proposals = lambda *a, _o=orig_prop, _b=prop_box, **kw: (_b.__setitem__(0, _b[0] + 1), _o(*a, **kw))[1]
            for idx, ts in enumerate(timestamps):
                assert clock.observe(idx, ts, 1, frames[idx]) is None
            assert not any(sequence_samples(clock.history, t) is not None for t in TEMPOS)
            assert dict(clock.appearance) == {}, (timestamps, mode, clock.appearance)
            assert prop_box[0] == 0, (timestamps, mode)
            if mode == 'all_blocked':
                assert seq_box[0] == 0, (timestamps, mode)

    # Exact 40ms boundary (1000, 1095, 1145): tempo=0.75 is just valid; all_blocked skips image merge & bank.
    for mode in ('all_blocked', 'partial'):
        clock = MoveClock(moves)
        clock.segment = 1
        clock.next_probe = 5000
        if mode == 'all_blocked':
            clock.cooldown[1] = 5000
        seq_box, prop_box = [0], [0]
        orig_seq, orig_prop = mc.sequence, clock.bank.proposals
        monkeypatch.setattr(mc, 'sequence', lambda h, t, _o=orig_seq, _b=seq_box: (_b.__setitem__(0, _b[0] + 1), _o(h, t))[1])
        clock.bank.proposals = lambda *a, _o=orig_prop, _b=prop_box, **kw: (_b.__setitem__(0, _b[0] + 1), _o(*a, **kw))[1]
        for idx, ts in enumerate((1000, 1095, 1145)):
            clock.observe(idx, ts, 1, frames[idx])
        assert any(sequence_samples(clock.history, t) is not None for t in TEMPOS)
        if mode == 'all_blocked':
            assert seq_box[0] == 0 and prop_box[0] == 0
            assert clock.appearance['skipped_searches'] == 1
            assert clock.appearance['skipped_cooldown'] == 2
            assert clock.appearance['skipped_probe_window'] == 1
            assert clock.appearance['not_evaluated'] == 3
        else:
            assert prop_box[0] == 1
            assert clock.appearance['skipped_cooldown'] == 0
            assert clock.appearance['skipped_probe_window'] == 2
            assert clock.appearance['not_evaluated'] == 2
            assert clock.appearance['skipped_searches'] == 0

    # Pending peak still confirms on a frame that is all_blocked AND has no valid tempo sequence.
    clock_peak = MoveClock(moves)
    clock_peak.segment = 1
    clock_peak.next_probe = 5000
    clock_peak.cooldown[1] = 5000
    for idx, ts in enumerate((1000, 1100)):
        clock_peak.observe(idx, ts, 1, frames[idx])
    clock_peak.peaks[2] = Forecast(2, 1, 1100, 1500, 0.9, 1.0, False, source='unver:seq')
    confirmed = clock_peak.observe(2, 1145, 1, frames[2])
    assert confirmed is not None and confirmed.move == 2 and confirmed.frame == 2 and confirmed.ms == 1145
    assert dict(clock_peak.appearance) == {}
