"""Offline regression tests for forecast local-evidence and per-frame subject summaries in frame traces."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
import threading
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder, SCHEMA_VERSION, TRACE_OWNER
from src.computer_use.fast_actor.learning.frame_trace_format import (
    ForecastTraceSnapshot,
    SampleTraceItem,
    format_frame_row,
    is_combat_priority,
    sample_item_fields,
)
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Sample, SceneState
from src.computer_use.realtime.move_clock import Forecast
from src.computer_use.realtime.subject_tracks import Subject
from src.computer_use.realtime.trajectory import Motion


def _bounded_close(recorder: EpisodeFrameTraceRecorder, *, limit_sec: float = 2.0):
    box: dict[str, object] = {}

    def target():
        try:
            box['value'] = recorder.close(reason='normal')
        except BaseException as exc:  # pragma: no cover - surfaced below
            box['error'] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=limit_sec)
    assert not thread.is_alive(), f'recorder.close() exceeded {limit_sec}s'
    if 'error' in box:
        raise box['error']  # type: ignore[misc]
    return box['value']


def _make_subject(
    number: int,
    *,
    x: float = 0.45,
    y: float = 0.52,
    age_ms: int = 240,
    speed: float = 0.31,
    acceleration: float = 0.05,
    expansion: float = 1.02,
    phase: str = 'sustained',
    views: bytes = b'PRIVATE_VIEW_DESCRIPTOR_BYTES',
) -> Subject:
    return Subject(number, x, y, age_ms, speed, acceleration, expansion, phase, views)


def _format_state(state: SceneState) -> tuple[SampleTraceItem, dict]:
    item = SampleTraceItem(dropped_before=0, **sample_item_fields(state))
    row = format_frame_row(
        item, index=1, frame_gap=0, dt_ms=33, image_rel=None, image_bytes=0,
        image_status='missing', priority=is_combat_priority(item),
    )
    return item, json.loads(json.dumps(row, allow_nan=False))


def test_forecast_branches_preserve_local_evidence_and_separate_subject_semantics():
    motion = Motion()
    impact_key = 'a' * 32
    cases = [
        (
            'prefix_aligned_hit',
            Forecast(
                move=96, frame=2232, ms=40127, contact_ms=40431, score=0.13634, tempo=1.0, validated=True,
                source='clip:motion:11924:11954', correction_ms=-179, subject=None,
                peak_frame=2230, region=(21, 71, 562, 1000), aligned_subject=265, motion_support=0.09554,
            ),
            {
                'move': 96, 'impact_key': None, 'frame': 2232, 'ms': 40127, 'contact_ms': 40431,
                'correction_ms': -179, 'score': 0.1363, 'tempo': 1.0, 'validated': True,
                'source': 'clip:motion:11924:11954', 'subject': None, 'peak_frame': 2230,
                'aligned_subject': 265, 'motion_support': 0.0955, 'region': [21, 71, 562, 1000],
            },
        ),
        (
            'prefix_independent_hit_without_aligned_subject',
            Forecast(
                move=14, frame=512, ms=9200, contact_ms=9680, score=0.3125, tempo=0.85, validated=True,
                source='clip:motion:100:130', correction_ms=-40, subject=None,
                peak_frame=511, region=(100, 140, 620, 890), aligned_subject=None, motion_support=0.2215,
            ),
            {
                'move': 14, 'impact_key': None, 'frame': 512, 'ms': 9200, 'contact_ms': 9680,
                'correction_ms': -40, 'score': 0.3125, 'tempo': 0.85, 'validated': True,
                'source': 'clip:motion:100:130', 'subject': None, 'peak_frame': 511,
                'aligned_subject': None, 'motion_support': 0.2215, 'region': [100, 140, 620, 890],
            },
        ),
        (
            'named_view_branch',
            Forecast(
                move=7, frame=801, ms=14100, contact_ms=14420, score=0.774, tempo=1.0, validated=True,
                source='view:overhead', correction_ms=-35, subject=19, mirrored=True, scales=(48, 96),
            ),
            {
                'move': 7, 'impact_key': None, 'frame': 801, 'ms': 14100, 'contact_ms': 14420,
                'correction_ms': -35, 'score': 0.774, 'tempo': 1.0, 'validated': True,
                'source': 'view:overhead', 'subject': 19, 'peak_frame': None,
                'aligned_subject': None, 'motion_support': None, 'region': None,
            },
        ),
        (
            'impact_branch',
            Forecast(
                move=None, frame=905, ms=16000, contact_ms=16310, score=0.618, tempo=1.15, validated=False,
                source='impact', correction_ms=0, subject=42, peak_frame=904, impact_key=impact_key,
            ),
            {
                'move': None, 'impact_key': impact_key, 'frame': 905, 'ms': 16000, 'contact_ms': 16310,
                'correction_ms': 0, 'score': 0.618, 'tempo': 1.15, 'validated': False,
                'source': 'impact', 'subject': 42, 'peak_frame': 904,
                'aligned_subject': None, 'motion_support': None, 'region': None,
            },
        ),
        ('no_forecast', None, None),
    ]

    for name, forecast, expected in cases:
        sample = Sample(100, 2000, 1, b'', 0.9, None, motion, 0, subjects=())
        item, row = _format_state(SceneState(sample, {}, (), forecast))
        assert row['forecast'] == expected, name
        assert row['subjects'] == [], name
        if forecast is None:
            assert item.forecast is None and is_combat_priority(item) is False
        else:
            assert isinstance(item.forecast, ForecastTraceSnapshot) and is_combat_priority(item) is True


def test_zero_empty_and_numpy_scalar_values_are_preserved_without_views_leak():
    zero_subject = Subject(
        np.int64(0), np.float32(0.0), np.float64(0.0), np.int64(0),  # type: ignore[arg-type]
        np.float32(0.0), np.float32(0.0), np.float32(0.0), '', b'SECRET_DESCRIPTOR_DO_NOT_SERIALIZE',  # type: ignore[arg-type]
    )
    zero_forecast = Forecast(
        move=0, frame=0, ms=0, contact_ms=0, score=0.0, tempo=0.0, validated=False, source='',
        correction_ms=0, subject=0, peak_frame=0,
        region=(np.int64(0), np.int64(0), np.int64(0), np.int64(0)),  # type: ignore[arg-type]
        aligned_subject=0, motion_support=0.0,
    )
    sample = Sample(0, 0, 0, b'', 0.0, None, Motion(), 0, subjects=(zero_subject,))
    item, row = _format_state(SceneState(sample, {}, (), zero_forecast))

    assert row['forecast'] == {
        'move': 0, 'impact_key': None, 'frame': 0, 'ms': 0, 'contact_ms': 0, 'correction_ms': 0,
        'score': 0.0, 'tempo': 0.0, 'validated': False, 'source': '', 'subject': 0,
        'peak_frame': 0, 'aligned_subject': 0, 'motion_support': 0.0, 'region': [0, 0, 0, 0],
    }
    assert row['subjects'] == [[0, 0.0, 0.0, 0, 0.0, 0.0, 0.0, '']]
    assert item.subjects == ((0, 0.0, 0.0, 0, 0.0, 0.0, 0.0, ''),)
    raw_json = json.dumps(row, allow_nan=False)
    assert 'SECRET_DESCRIPTOR_DO_NOT_SERIALIZE' not in raw_json and '"views"' not in raw_json


def test_queue_snapshot_immutability_isolates_producer_and_formatter_mutations():
    mutable_region = [20, 40, 500, 900]
    subject_a = _make_subject(265, x=0.41, y=0.33, age_ms=190, phase='sustained', views=b'RAW_VIEW_A')
    mutable_subjects = [subject_a]
    fake_forecast = NS(
        move=96, impact_key=None, frame=2232, ms=40127, contact_ms=40431, correction_ms=-179,
        score=0.1363, tempo=1.0, validated=True, source='clip:motion:1:2', subject=None,
        peak_frame=2230, aligned_subject=265, motion_support=0.0955, region=mutable_region,
    )
    fake_sample = NS(
        frame=2232, ms=40127, policy=14, segment=19, jpeg=b'', level=0.8, obscured=False,
        resources=(), loss=None, subjects=mutable_subjects,
    )
    item = SampleTraceItem(
        dropped_before=0,
        **sample_item_fields(NS(sample=fake_sample, predictions=(), forecast=fake_forecast, unavailable=frozenset())),
    )

    mutable_region[:] = [999, 999, 999, 999]
    mutable_subjects.append(_make_subject(999, views=b'RAW_VIEW_B'))
    fake_forecast.aligned_subject = 999

    assert item.forecast is not None
    assert item.forecast.region == (20, 40, 500, 900)
    assert item.forecast.aligned_subject == 265
    assert item.subjects == (tuple(subject_a.summary()),)

    with pytest.raises(FrozenInstanceError):
        item.forecast.aligned_subject = 1  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        item.subjects = ()  # type: ignore[misc]

    row1 = format_frame_row(
        item, index=1, frame_gap=0, dt_ms=34, image_rel=None, image_bytes=0, image_status='missing', priority=True,
    )
    row1['forecast']['region'][0] = -1
    row1['forecast']['aligned_subject'] = -1
    row1['subjects'][0][0] = -1
    row1['subjects'].append([999])

    row2 = format_frame_row(
        item, index=1, frame_gap=0, dt_ms=34, image_rel=None, image_bytes=0, image_status='missing', priority=True,
    )
    assert row2['forecast']['region'] == [20, 40, 500, 900]
    assert row2['forecast']['aligned_subject'] == 265
    assert row2['subjects'] == [subject_a.summary()]


def test_end_to_end_enqueue_to_disk_joins_peak_frame_subjects_and_preserves_eviction_budget(tmp_path):
    rec = EpisodeFrameTraceRecorder(
        tmp_path, label='r171_offline', application='offline_test_app',
        viewport=(512, 288), max_frames=3, max_bytes=90, max_segments=4,
    )
    motion = Motion()
    jpg = lambda tag: b'\xff\xd8' + tag.encode('ascii') * 23  # 25 bytes each -> fits 3 JPEGs (75 <= 90)
    peak_subjects = tuple(
        _make_subject(
            260 + idx, x=round(0.12 + idx * 0.08, 4), y=round(0.25 + idx * 0.06, 4),
            age_ms=180 if idx == 5 else idx * 40, speed=round(0.15 + idx * 0.05, 3),
            acceleration=0.0, expansion=1.0,
            phase='sustained' if idx == 5 else ('acquiring' if idx < 2 else 'texture_track'),
            views=f'PRIVATE_VIEWS_{idx}'.encode('ascii'),
        )
        for idx in range(7)
    )
    assert peak_subjects[5].number == 265

    # Routine frames with subjects (must NOT be promoted to combat priority).
    rec.enqueue_sample(SceneState(Sample(2228, 40025, 14, jpg('a'), 0.85, None, motion, 19, subjects=(peak_subjects[0],)), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(2229, 40059, 14, jpg('b'), 0.85, None, motion, 19, subjects=()), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(2230, 40093, 14, jpg('c'), 0.85, None, motion, 19, subjects=peak_subjects), {}, (), None))

    # Confirmation frame 2232 has empty subjects and prefix forecast pointing to peak_frame=2230.
    prefix_fc = Forecast(
        move=96, frame=2232, ms=40127, contact_ms=40431, score=0.1363, tempo=1.0, validated=True,
        source='offline:motion:11924:11954', correction_ms=-179, subject=None,
        peak_frame=2230, region=(21, 71, 562, 1000), aligned_subject=265, motion_support=0.0955,
    )
    rec.enqueue_sample(SceneState(Sample(2232, 40127, 14, jpg('d'), 0.85, None, motion, 19, subjects=()), {}, (), prefix_fc))

    # Independent prefix hit on 2233 + named view on 2234 + impact forecast on 2235.
    other_subject = _make_subject(300, x=0.91, y=0.88, age_ms=50, phase='acquiring', views=b'PRIVATE_VIEWS_300')
    independent_fc = Forecast(
        move=97, frame=2233, ms=40161, contact_ms=40520, score=0.295, tempo=1.0, validated=True,
        source='offline:motion:200:230', correction_ms=-50, subject=None,
        peak_frame=2232, region=(120, 180, 640, 820), aligned_subject=None, motion_support=0.214,
    )
    rec.enqueue_sample(SceneState(Sample(2233, 40161, 14, jpg('e'), 0.85, None, motion, 19, subjects=(other_subject,)), {}, (), independent_fc))

    named_fc = Forecast(
        move=12, frame=2234, ms=40195, contact_ms=40500, score=0.71, tempo=1.0, validated=True,
        source='view:thrust', correction_ms=-25, subject=300,
    )
    rec.enqueue_sample(SceneState(Sample(2234, 40195, 14, jpg('f'), 0.85, None, motion, 19, subjects=(other_subject,)), {}, (), named_fc))

    impact_key = 'b' * 32
    impact_fc = Forecast(
        move=None, frame=2235, ms=40229, contact_ms=40590, score=0.64, tempo=1.0, validated=False,
        source='impact', correction_ms=0, subject=300, peak_frame=2234, impact_key=impact_key,
    )
    rec.enqueue_sample(SceneState(Sample(2235, 40229, 14, jpg('g'), 0.85, None, motion, 19, subjects=()), {}, (), impact_fc))

    stats = _bounded_close(rec)
    assert stats['status'] == 'closed' and stats['counts']['frames_written'] == 7 and stats['counts']['write_errors'] == 0
    assert stats['counts']['retained_jpegs'] == 3 and stats['counts']['retained_jpeg_bytes'] <= 90

    assert rec.dir is not None
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    assert meta['owner'] == TRACE_OWNER and meta['schema_version'] == SCHEMA_VERSION
    assert sorted(p.name for p in (rec.dir / 'images').iterdir()) == [
        'f002233_00040161.jpg', 'f002234_00040195.jpg', 'f002235_00040229.jpg',
    ]

    raw_lines = [
        line for seg in meta['files']['frames_segments']
        for line in (rec.dir / seg).read_text(encoding='utf-8').splitlines()
    ]
    assert len(raw_lines) == 7
    raw_blob = '\n'.join(raw_lines)
    assert 'PRIVATE_VIEWS_' not in raw_blob and '"views"' not in raw_blob

    by_frame = {row['frame']: row for row in (json.loads(line) for line in raw_lines)}
    assert all('subjects' in row and isinstance(row['subjects'], list) for row in by_frame.values())
    assert by_frame[2229]['subjects'] == []
    assert by_frame[2230]['priority'] is False
    assert by_frame[2230]['subjects'] == [s.summary() for s in peak_subjects]

    # Confirmation frame 2232 keeps its own empty subjects (no backfill from peak 2230) and joins via peak_frame.
    fc_2232 = by_frame[2232]['forecast']
    assert by_frame[2232]['subjects'] == [] and fc_2232['subject'] is None
    assert fc_2232['aligned_subject'] == 265 and fc_2232['peak_frame'] == 2230
    assert fc_2232['motion_support'] == 0.0955 and fc_2232['region'] == [21, 71, 562, 1000]
    assert fc_2232['correction_ms'] == -179

    matched = [s for s in by_frame[fc_2232['peak_frame']]['subjects'] if s[0] == fc_2232['aligned_subject']]
    assert len(matched) == 1
    left, top, right, bottom = fc_2232['region']
    assert left <= 1000 * matched[0][1] <= right and top <= 1000 * matched[0][2] <= bottom
    assert matched[0][3] >= 120 * fc_2232['tempo']

    fc_2233 = by_frame[2233]['forecast']
    assert fc_2233['subject'] is None and fc_2233['aligned_subject'] is None
    assert fc_2233['peak_frame'] == 2232 and fc_2233['motion_support'] == 0.214
    assert fc_2233['region'] == [120, 180, 640, 820] and fc_2233['correction_ms'] == -50
    assert by_frame[2233]['subjects'] == [other_subject.summary()]

    fc_2234 = by_frame[2234]['forecast']
    assert fc_2234['subject'] == 300 and fc_2234['correction_ms'] == -25
    assert fc_2234['peak_frame'] is None and fc_2234['aligned_subject'] is None
    assert fc_2234['motion_support'] is None and fc_2234['region'] is None

    fc_2235 = by_frame[2235]['forecast']
    assert fc_2235['move'] is None and fc_2235['impact_key'] == impact_key
    assert fc_2235['subject'] == 300 and fc_2235['peak_frame'] == 2234 and fc_2235['correction_ms'] == 0
    assert fc_2235['aligned_subject'] is None and fc_2235['motion_support'] is None and fc_2235['region'] is None
    assert by_frame[2235]['subjects'] == []


def test_episode_sample_writes_empty_subjects_list_when_opt_in_trace_attached(tmp_path):
    episode = Episode((160, 90), None, (), frozenset(), {'w'})
    rec = EpisodeFrameTraceRecorder(tmp_path, label='ep', viewport=(160, 90))
    episode.attach_trace(rec)

    blank = np.zeros((90, 160, 3), dtype=np.uint8)
    episode.sample(1, 40, blank, 1)
    stats = _bounded_close(rec)
    assert stats['status'] == 'closed' and stats['counts']['frames_written'] == 1
    assert rec.dir is not None
    rows = [json.loads(line) for line in (rec.dir / 'frames.jsonl').read_text(encoding='utf-8').splitlines()]
    assert len(rows) == 1 and rows[0]['subjects'] == [] and rows[0]['forecast'] is None
