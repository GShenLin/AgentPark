"""Tests for unbounded unique evidence admission, merge retention, idempotency, retrieval, and indexing."""
from collections import Counter
from dataclasses import replace

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording import Clip, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.realtime.move_clock import Forecast, Move, MoveClock, Prefix
from src.computer_use.realtime.phase_match import NamedView, Study, View
from src.computer_use.realtime.prefix_bank import PrefixBank
from src.computer_use.realtime.prefix_match import GRID
from src.computer_use.realtime.subject_tracks import Subject
from tests.test_computer_use_move_clock import NOTE, film, observe, trained


def _patterned_clip(seed: int, *, shift: int = 0):
    rng = np.random.default_rng(seed)
    images = []
    for i in range(40):
        frame = rng.integers(0, 20, (112, 192, 3), dtype=np.uint8)
        if 9 <= i <= 15:
            frame[22:90, 48 + shift:144 + shift] = rng.integers(10, 250, (68, 96, 3), dtype=np.uint8)
        images.append(Sample(i, i * 40, 1, cv2.imencode('.jpg', frame)[1].tobytes(), None, None, None, 0))
    return Clip(tuple(images), (), (), ())


def _make_view(seed: int, source: str, *, verified: bool = False, anchor: int = 10) -> NamedView:
    poses = np.random.default_rng(seed).integers(10, 245, size=600, dtype=np.uint8).tobytes().hex()
    return NamedView(subject=1, anchor=anchor, lead_ms=240, span_ms=200, poses=poses,
                     threshold=0.72, margin=0.15, source=source, verified=verified)


def _make_prefix(seed: int, source: str, *, verified: bool = False, h: int = 12, w: int = 16) -> Prefix:
    data = np.random.default_rng(seed).integers(0, 255, size=(h, w, 4), dtype=np.uint8)
    return Prefix(source=source, width=w, height=h, lead_ms=240, threshold=0.7,
                  verified=verified, features=data.tobytes().hex())


def _reload_motor(tmp_path, name: str, motor: MotorMemory) -> MotorMemory:
    strategy = Strategy()
    strategy.detectors.motor = motor
    store = Archive(tmp_path / f'{name}.json', f'app_{name}')
    store.save(strategy)
    reloaded = Strategy()
    store.restore(reloaded)
    return reloaded.detectors.motor


def _observe_view_blobs(clock: MoveClock, raw_poses: bytes):
    blank = np.zeros((112, 192, 3), dtype=np.uint8)
    chunks = [raw_poses[k * 200:(k + 1) * 200] for k in range(3)]
    hits = []
    for frame_idx, (ms, blob) in enumerate(((1000, chunks[0]), (1100, chunks[1]), (1200, chunks[2]), (1240, chunks[2]))):
        got = clock.observe(frame_idx, ms, 1, blank, subjects=(Subject(9, 0.5, 0.5, 0.2, 0.3, 400, 1.0, 'moving', blob),))
        if got is not None:
            hits.append(got)
    return hits


def test_advance_retains_fifth_through_ninth_unique_prefixes_reloads_and_retrieves(tmp_path):
    motor = trained()
    move_id = motor.moves[0].number
    expected_sources = [motor.moves[0].prefixes[0].source]
    distinct_clip = None
    distinct_source = None

    for idx, shift in enumerate((2, 4, 6, 8, 10, 12, 14, 16), start=2):
        # Use a distinct texture pattern on the 6th sample so retrieval proves the 5th+ prefix itself matches.
        clip = _patterned_clip(100 + idx, shift=shift) if idx == 6 else film(shift)
        digest = fingerprint(clip)
        rows = motor.advance(clip, [NOTE.model_copy(update=dict(move=move_id))], digest)
        assert rows[0]['status'] == 'shadow'
        src = f'{digest}:motion:{NOTE.windup}:{NOTE.contact}'
        expected_sources.append(src)
        if idx == 6:
            distinct_clip = clip
            distinct_source = src
        prefixes = motor.moves[0].prefixes
        assert len(prefixes) == idx
        assert src in {p.source for p in prefixes}

    assert len(motor.moves[0].prefixes) == 9
    assert {p.source for p in motor.moves[0].prefixes} == set(expected_sources)

    # Save and reload via Archive; all 9 unique prefixes must survive intact.
    reloaded_motor = _reload_motor(tmp_path, 'admission', motor)
    assert len(reloaded_motor.moves[0].prefixes) == 9
    assert {p.source for p in reloaded_motor.moves[0].prefixes} == set(expected_sources)

    # Retrieval test: a held-out translated clip of the 6th sample (shift +4) must be retrieved via the 6th prefix.
    probe_clip = _patterned_clip(106, shift=14)
    forecasts = observe(reloaded_motor, probe_clip)
    assert len(forecasts) == 1
    assert forecasts[0].move == move_id
    assert forecasts[0].source == distinct_source

    # Independent validation on the held-out clip validates the 6th prefix without dropping earlier evidence.
    val_clip = replace(probe_clip, forecasts=forecasts)
    changed = reloaded_motor.advance(val_clip, [NOTE.model_copy(update=dict(move=move_id))], fingerprint(val_clip))
    assert changed[0]['status'] == 'calibrated'
    restored_move = reloaded_motor.moves[0]
    assert restored_move.validated is True
    assert len(restored_move.prefixes) == 10
    assert restored_move.prefixes[0].source == distinct_source
    assert restored_move.prefixes[0].verified is True

    # Self-validation on the training clip itself is rejected even if reviewed history rotated past 64.
    assert distinct_clip is not None
    self_digest = fingerprint(distinct_clip)
    reloaded_motor.reviewed.clear()
    self_forecast = Forecast(move_id, NOTE.windup + 1, 640, 840, 0.99, 1.0, False, distinct_source)
    before_outcomes = list(restored_move.recent_outcomes)
    before_residuals = list(restored_move.residuals)
    rows = reloaded_motor.advance(
        replace(distinct_clip, forecasts=(self_forecast,)),
        [NOTE.model_copy(update=dict(move=move_id))],
        self_digest,
    )
    assert rows[0]['timing_result'] == 'same_source_clip'
    assert restored_move.recent_outcomes == before_outcomes
    assert restored_move.residuals == before_residuals
    assert len(restored_move.prefixes) == 10


def test_advance_retains_beyond_fourth_unique_view_and_retrieves_from_phases(tmp_path):
    motor = trained()
    move_id = motor.moves[0].number
    expected_views = []
    sixth_poses = None
    sixth_source = None

    for idx in range(1, 7):
        base = film(idx)
        poses = np.random.default_rng(500 + idx).integers(10, 245, size=600, dtype=np.uint8).tobytes()
        subject = Subject(idx, 0.5, 0.5, 0.2, 0.3, 400, 1.0, 'moving', poses[:200])
        samples = tuple(replace(s, subjects=(subject,)) if s.frame == NOTE.windup else s for s in base.samples)
        candidate = View(subject=idx, anchor=NOTE.windup, lead_ms=240, span_ms=200,
                         poses=poses.hex(), threshold=0.72, margin=0.15)
        study = Study(frame=NOTE.contact, at_ms=NOTE.contact * 40, tested=1, passes=1, candidates=[candidate])
        clip = replace(base, samples=samples, studies=(study,))
        digest = f'view-clip-{idx}'
        rows = motor.advance(clip, [NOTE.model_copy(update=dict(move=move_id))], digest)
        assert rows[0]['tracking'] == 'replayed'
        src = f'{digest}:track:{idx}:{NOTE.windup}'
        expected_views.append(src)
        assert len(motor.moves[0].views) == idx
        assert src in {v.source for v in motor.moves[0].views}
        if idx == 6:
            sixth_poses = poses
            sixth_source = src

    assert len(motor.moves[0].views) == 6
    assert {v.source for v in motor.moves[0].views} == set(expected_views)

    reloaded_motor = _reload_motor(tmp_path, 'views', motor)
    assert len(reloaded_motor.moves[0].views) == 6
    assert sixth_poses is not None and sixth_source is not None
    hits = _observe_view_blobs(MoveClock(reloaded_motor.moves), sixth_poses)
    assert any(h.move == move_id and h.source == sixth_source for h in hits)


def test_same_source_idempotency_and_no_repeated_credit_from_single_clip():
    motor = trained()
    move = motor.moves[0]
    first_src = move.prefixes[0].source
    first_digest = first_src.partition(':')[0]

    # 1) Immediate replay of the same clip digest is a strict no-op.
    clip0 = film(0)
    assert motor.advance(clip0, [NOTE.model_copy(update=dict(move=1))], first_digest) == []
    assert len(move.prefixes) == 1 and not move.validated

    # 2) Same-digest forecast cannot self-validate even if reviewed cache rolled past 64 clips.
    motor.reviewed.clear()
    self_f = Forecast(1, NOTE.windup + 1, 640, 840, 0.99, 1.0, False, first_src)
    rows = motor.advance(replace(clip0, forecasts=(self_f,)), [NOTE.model_copy(update=dict(move=1))], first_digest)
    assert rows[0]['timing_result'] == 'same_source_clip'
    assert not move.validated
    assert not move.residuals
    assert not move.recent_outcomes
    assert len(move.prefixes) == 1

    # 3) An independent clip validates the first prefix once; two strikes in the same clip do not double-credit.
    clip1 = film(8)
    digest1 = fingerprint(clip1)
    f1 = Forecast(1, NOTE.windup + 1, 640, 840, 0.95, 1.0, False, first_src)
    f2 = Forecast(1, NOTE.windup + 2, 680, 880, 0.96, 1.0, False, first_src)
    note1 = NOTE.model_copy(update=dict(move=1, windup=15, contact=21))
    note2 = NOTE.model_copy(update=dict(move=1, windup=16, contact=22))
    motor.advance(replace(clip1, forecasts=(f1, f2)), [note1, note2], digest1)
    assert move.validated is True
    assert move.prefixes[0].source == first_src and move.prefixes[0].verified is True
    assert len(move.recent_outcomes) == 1
    assert len(move.residuals) == 1
    threshold_after_first = move.prefixes[0].threshold

    # 4) Re-submitting clip1 after reviewed rollover neither duplicates sources nor re-credits or downgrades verified.
    motor.reviewed.clear()
    rows = motor.advance(replace(clip1, forecasts=(f1,)), [note1], digest1)
    assert rows[0]['timing_result'] == 'same_source_clip'
    assert len(move.recent_outcomes) == 1
    assert len(move.residuals) == 1
    assert move.prefixes[0].source == first_src
    assert move.prefixes[0].verified is True
    assert move.prefixes[0].threshold == threshold_after_first
    assert len(move.prefixes) == len({p.source for p in move.prefixes})


def test_merge_preserves_all_unique_prefixes_and_views_and_verified_status(tmp_path):
    shared_src = 'shared_clip:motion:10:18'
    dst_prefixes = [
        _make_prefix(1, shared_src, verified=True),
        _make_prefix(2, 'dst_a:motion:10:18'),
        _make_prefix(3, 'dst_b:motion:10:18'),
        _make_prefix(4, 'dst_c:motion:10:18'),
    ]
    src_prefixes = [
        _make_prefix(1, shared_src, verified=False),
        _make_prefix(5, 'src_a:motion:10:18'),
        _make_prefix(6, 'src_b:motion:10:18'),
        _make_prefix(7, 'src_c:motion:10:18', verified=True),
    ]
    dst_views = [_make_view(10 + i, f'dst_v{i}:track:1:10', verified=(i == 0)) for i in range(4)]
    src_views = [
        _make_view(10, 'dst_v0:track:1:10', verified=False),
        _make_view(20, 'src_v1:track:1:10'),
        _make_view(21, 'src_v2:track:1:10'),
    ]

    dst = Move(number=1, name='canonical', prefixes=dst_prefixes, views=dst_views)
    src = Move(number=2, name='duplicate', prefixes=src_prefixes, views=src_views)
    motor = MotorMemory(moves=[dst, src], serial=2)

    assert motor.merge(2, 1) is True
    assert len(motor.moves) == 1
    merged = motor.moves[0]
    assert merged.number == 1
    # 4 dst + 3 new unique src prefixes = 7 (zero lost, shared source deduplicated).
    assert len(merged.prefixes) == 7
    assert len({p.source for p in merged.prefixes}) == 7
    by_p = {p.source: p for p in merged.prefixes}
    assert by_p[shared_src].verified is True
    assert by_p['src_c:motion:10:18'].verified is True
    assert [p.verified for p in merged.prefixes[:2]] == [True, True]
    # 4 dst + 2 new unique src views = 6 (zero lost, shared view deduplicated with verified preserved).
    assert len(merged.views) == 6
    assert len({v.source for v in merged.views}) == 6
    assert merged.views[0].source == 'dst_v0:track:1:10'
    assert merged.views[0].verified is True
    # Merge never invents validation credit without residuals + positive classification history.
    assert merged.validated is False

    # Reload via Archive and verify both prefix bank and phases index all merged entries.
    reloaded_motor = _reload_motor(tmp_path, 'merged', motor)
    clock = MoveClock(reloaded_motor.moves)
    assert len(clock.templates) == 7
    assert len(clock.named) == 6
    assert len(clock.bank.templates) == 7

    # Verify the 6th view (merged from src) is genuinely retrievable via MoveClock/Phases.
    target_view = next(v for v in merged.views if v.source == 'src_v2:track:1:10')
    hits = _observe_view_blobs(clock, bytes.fromhex(target_view.poses))
    assert any(h.move == 1 and h.source == 'src_v2:track:1:10' for h in hits)


def test_self_refutation_blocked_on_origin_clip_while_independent_false_alarms_apply():
    motor = trained()
    move = motor.moves[0]
    src = move.prefixes[0].source
    origin_digest = src.split(':')[0]
    orig_threshold = move.prefixes[0].threshold
    self_alarm = Forecast(1, NOTE.windup + 1, 640, 840, 0.99, 1.0, False, src)

    # Repeating false_alarms from the template's own origin clip (even after reviewed rollover) must NOT refute it.
    for _ in range(3):
        motor.reviewed.clear()
        rows = motor.advance(replace(film(0), forecasts=(self_alarm,)), [], origin_digest, false_alarms=[self_alarm.frame])
        assert rows == [dict(move=1, frame=self_alarm.frame, status='same_source_clip', score=0.99)]
    assert move.rejected == 0
    assert move.recent_outcomes == []
    assert move.prefixes[0].threshold == orig_threshold

    # A different clip that also contributed its own template to the same move CAN still refute the first template.
    clip_b = film(8)
    digest_b = fingerprint(clip_b)
    motor.advance(clip_b, [NOTE.model_copy(update=dict(move=1))], digest_b)
    assert len(move.prefixes) == 2
    motor.reviewed.clear()
    rows_b = motor.advance(replace(clip_b, forecasts=(self_alarm,)), [], digest_b, false_alarms=[self_alarm.frame])
    assert rows_b == [dict(move=1, frame=self_alarm.frame, status='refuted', score=0.99)]
    assert move.rejected == 1
    assert move.recent_outcomes == [False]
    assert move.prefixes[0].threshold > orig_threshold

    # Multiple distinct real false alarms in an independent clip must all be recorded (never collapsed).
    clip_c = film(12)
    digest_c = fingerprint(clip_c)
    alarm_1 = Forecast(1, NOTE.windup + 1, 640, 840, 0.91, 1.0, False, src)
    alarm_2 = Forecast(1, NOTE.windup + 5, 800, 1000, 0.92, 1.0, False, src)
    rows_c = motor.advance(
        replace(clip_c, forecasts=(alarm_1, alarm_2)),
        [],
        digest_c,
        false_alarms=[alarm_1.frame, alarm_2.frame],
    )
    assert [r['status'] for r in rows_c] == ['refuted', 'refuted']
    assert move.rejected == 3
    assert move.recent_outcomes == [False, False, False]


def test_prefix_bank_and_move_clock_synthetic_multiscale_interleaved_shapes_and_empty_edges(tmp_path):
    rng = np.random.default_rng(2026)
    width, height = GRID
    # Construct 3 distinct views with clear directional motion contrast on channel 3 (so motion_support > 0).
    views = []
    for v_idx in range(3):
        view = rng.integers(20, 235, size=(height, width, 4), dtype=np.uint8)
        # Ensure channel 3 has unambiguous strong positive/negative motion around neutral 128.
        delta = np.where(rng.random((height, width)) > 0.5, 220, 35).astype(np.uint8)
        view[:, :, 3] = delta
        # Ensure channel ordering (first, middle, last) is distinct across view index.
        view[:, :, 0] = np.clip(view[:, :, 0].astype(np.int16) - 10 * v_idx, 0, 255).astype(np.uint8)
        views.append(view)

    # Empty bank and empty views edge cases.
    empty_bank = PrefixBank([])
    assert empty_bank.search(views).shape == (len(views), 0)
    assert list(empty_bank.proposals(views, Counter())) == []

    # Interleave identical shapes and distinct scales, mixing planted targets, distractors, and a flat template.
    planted = {}  # template_index -> (view_idx, y, x, h, w)
    templates: list[Prefix] = []

    def add_random(tag: str, h: int, w: int):
        patch = rng.integers(0, 255, size=(h, w, 4), dtype=np.uint8)
        templates.append(Prefix(source=tag, width=w, height=h, lead_ms=240, threshold=0.95, features=patch.tobytes().hex()))

    def add_planted(tag: str, v_idx: int, y: int, x: int, h: int, w: int):
        patch = views[v_idx][y:y + h, x:x + w].copy()
        planted[len(templates)] = (v_idx, y, x, h, w)
        templates.append(Prefix(source=tag, width=w, height=h, lead_ms=240, threshold=0.95, features=patch.tobytes().hex()))

    add_random('d0:motion:1:2', 10, 14)
    add_planted('p1:motion:1:2', 0, 3, 7, 14, 18)          # interior target, shape (14, 18)
    add_planted('p2:motion:1:2', 1, 18, 34, 10, 14)        # bottom-right corner, SAME shape (10, 14) as idx 0
    flat = np.full((8, 12, 4), 128, dtype=np.uint8)
    templates.append(Prefix(source='flat:motion:1:2', width=12, height=8, lead_ms=240, threshold=0.5, features=flat.tobytes().hex()))
    add_random('d4:motion:1:2', 14, 18)                    # interleaved SAME shape (14, 18) as idx 1
    add_planted('p5:motion:1:2', 2, 0, 0, 6, 8)            # top-left origin (0, 0), small scale (6, 8)
    add_random('d6:motion:1:2', 10, 14)                    # 3rd interleaved (10, 14)
    add_planted('p7:motion:1:2', 2, 14, 30, 14, 18)        # bottom-right corner, 3rd interleaved (14, 18)
    add_random('d8:motion:1:2', 7, 9)
    add_random('d9:motion:1:2', 16, 22)
    add_planted('p10:motion:1:2', 0, 5, 19, 12, 16)        # mid-frame target, scale (12, 16)
    add_random('d11:motion:1:2', 20, 28)

    bank = PrefixBank(templates)
    assert bank.search([]).shape == (0, len(templates))

    # Exact numerical alignment against cv2.matchTemplate across all 3 views x 12 interleaved templates.
    actual = bank.search(views)
    expected = np.array([
        [
            0.0 if t.source.startswith('flat:')
            else cv2.minMaxLoc(cv2.matchTemplate(v, t.array(), cv2.TM_CCOEFF_NORMED))[1]
            for t in templates
        ]
        for v in views
    ])
    np.testing.assert_allclose(actual, expected, atol=1e-5)

    # Proposals must hit every planted target with exact (view_idx, template_idx) and normalized region coordinates.
    counts = Counter()
    hits = {(i, j): (score, region, support) for i, j, score, region, support in bank.proposals(views, counts)}
    expected_hits = {(v_idx, j) for j, (v_idx, *_) in planted.items()}
    assert set(hits) == expected_hits
    assert counts['ordered'] == len(planted)
    for j, (v_idx, y, x, h, w) in planted.items():
        score, region, support = hits[(v_idx, j)]
        expected_region = tuple(round(1000 * val / dim) for val, dim in zip((x, y, x + w, y + h), GRID * 2))
        assert score >= 0.999
        assert region == expected_region
        assert support > 0.0

    # Reload a multi-prefix (12) + multi-view (6) Move through Archive and confirm full MoveClock indexing.
    multi_views = [_make_view(300 + k, f'mv{k}:track:1:10', verified=(k == 0)) for k in range(6)]
    move = Move(number=1, name='multiscale', prefixes=templates, views=multi_views)
    reloaded_motor = _reload_motor(tmp_path, 'synthetic', MotorMemory(moves=[move], serial=1))
    clock = MoveClock(reloaded_motor.moves)
    assert len(clock.templates) == len(templates) == 12
    assert len(clock.named) == len(multi_views) == 6
    np.testing.assert_allclose(clock.bank.search(views), expected, atol=1e-5)
