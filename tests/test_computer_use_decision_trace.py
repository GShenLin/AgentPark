"""Headless offline regression tests for bounded long-batch decision tracing under trace_frames=True."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import threading
from time import perf_counter, sleep
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor import live_session
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.frame_trace import (
    EpisodeFrameTraceRecorder,
    SCHEMA_VERSION,
    TRACE_OWNER,
)
from src.computer_use.fast_actor.learning.receipt import handoff, local_timing
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample, SceneState
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_diagnostics import LiveFrameRecorder, MAX_FRAMES_PER_ROUND
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.policy import Box
from src.computer_use.realtime.trajectory import Motion


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        if predicate():
            return
        sleep(0.01)
    raise AssertionError('Condition not met before timeout.')


def _make_jpeg_bytes(tag: str, *, pad: int = 0) -> bytes:
    body = f'DEC:{tag}'.encode('ascii') + (b'x' * pad)
    return b'\xff\xd8\xff\xe0' + body + b'\xff\xd9'


def _make_b64_jpeg(tag: str, *, pad: int = 0) -> str:
    return base64.b64encode(_make_jpeg_bytes(tag, pad=pad)).decode('ascii')


def _read_all_decisions(trace_dir: Path, meta: dict) -> list[dict]:
    rows: list[dict] = []
    for seg in meta['files']['decisions_segments']:
        for line in (trace_dir / seg).read_text(encoding='utf-8').splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _find_decision_by_frame(trace_dir: Path, meta: dict, frame: int) -> dict | None:
    """Demonstrates exact second-half lookup by actual frame using meta['decisions']['segments']."""
    for seg in meta['decisions']['segments']:
        if seg['first_frame'] <= frame <= seg['last_frame']:
            for line in (trace_dir / seg['file']).read_text(encoding='utf-8').splitlines():
                row = json.loads(line)
                if row['frame'] == frame:
                    return row
    return None


def test_long_batch_covers_61st_and_second_half_with_exact_images_and_input_cross_check(tmp_path):
    """Covers >60 decisions (130 total) even when sampled frames rarely overlap and evict aggressively."""
    rec = EpisodeFrameTraceRecorder(
        tmp_path, label='r198', viewport=(1280, 720),
        max_frames=10, max_bytes=2000,  # Sampled frames roll aggressively!
        max_decisions=256, max_decision_bytes=4 * 1024 * 1024, max_segments=2,
        decision_queue_size=256,
    )
    motion = Motion(None, ())
    # 40 sampled frames at seq = 4, 8, ..., 160 (will evict down to 10 in images/)
    for i in range(1, 41):
        rec.enqueue_sample(SceneState(Sample(i * 4, i * 100, 1, _make_jpeg_bytes(f's{i}'), 0.9, None, motion, 0), {}, (), None))

    # 130 decisions across 410s at frames that mostly do NOT appear in frames.jsonl!
    expected_bytes: dict[int, bytes] = {}
    for d in range(1, 131):
        frame_seq = 2 + (d - 1) * 173  # Almost never a multiple of 4!
        at_ms = 323 + (d - 1) * 3150
        decided_ms = at_ms + 1100
        raw_jpg = _make_jpeg_bytes(f'd{d}_f{frame_seq}')
        expected_bytes[frame_seq] = raw_jpg
        is_maintain = (d == 61)
        is_terminal = (d == 130)
        kind = 'maintain' if is_maintain else ('done' if is_terminal else 'drive')
        policy = None if (is_maintain or is_terminal) else d
        disp = 'maintain' if is_maintain else ('terminal' if is_terminal else 'queued_pending')
        raw_drive = None if policy is None else Drive(view='pan', keys=['w'], travel=True, aim_x=640 + (d % 50))
        assert rec.enqueue_decision(
            frame_seq=frame_seq, at_ms=at_ms, decided_ms=decided_ms, policy=policy, disposition=disp,
            b64_jpeg=base64.b64encode(raw_jpg).decode('ascii'),
            decision_kind=kind, summary=f'decision {d}',
            state={'dispatched': ['w'], 'relative_counts': [10, 0], 'held': ['w'], 'stuck': False},
            raw_drive=raw_drive, inference_ms=1100, viewport=(1280, 720),
        ) is True
        # Only EVEN policies actually dispatched input edges (odd policies were queued_pending but never dispatched!).
        if policy is not None and policy % 2 == 0:
            rec.enqueue_edge(Edge(decided_ms + 15, policy, 'w', True, 0, 0, None, False, 'keys'))

    stats = rec.close(reason='review_complete')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    assert stats['status'] == 'closed' and meta['status'] == 'closed'
    assert meta['owner'] == TRACE_OWNER and meta['schema_version'] == SCHEMA_VERSION
    assert stats['counts']['decisions_written'] == 130
    assert stats['counts']['retained_decision_jpegs'] == 130
    assert stats['counts']['evicted_decision_jpegs'] == 0
    assert stats['counts']['evicted_jpegs'] == 30  # Sampled frames evicted, NEVER touched decision_images!

    dec_meta = meta['decisions']
    assert dec_meta['retained_rows'] == 130 and dec_meta['evicted_rows'] == 0
    assert dec_meta['retained_rows_range']['first_index'] == 1 and dec_meta['retained_rows_range']['last_index'] == 130
    assert dec_meta['retained_images_range']['first_index'] == 1 and dec_meta['retained_images_range']['last_index'] == 130
    assert all(v == 0 for v in dec_meta['missing_reasons'].values())

    # Verify 61st decision AND late second-half decisions (#62, #118, #130) by actual frame!
    for idx in (1, 60, 61, 62, 118, 130):
        fseq = 2 + (idx - 1) * 173
        row = _find_decision_by_frame(rec.dir, meta, fseq)
        assert row is not None and row['index'] == idx and row['frame'] == fseq
        assert row['at_ms'] == 323 + (idx - 1) * 3150
        assert row['decided_ms'] == row['at_ms'] + 1100
        assert row['image_status'] == 'ok' and row['image'].startswith('decision_images/')
        assert (rec.dir / row['image']).read_bytes() == expected_bytes[fseq]

    # Verify dispatch truth comes from inputs.jsonl, never falsely claimed by decision row!
    edges = [json.loads(line) for seg in meta['files']['inputs_segments'] for line in (rec.dir / seg).read_text(encoding='utf-8').splitlines()]
    dispatched_policies = {e['policy'] for e in edges}
    row_117 = _find_decision_by_frame(rec.dir, meta, 2 + 116 * 173)
    row_118 = _find_decision_by_frame(rec.dir, meta, 2 + 117 * 173)
    assert row_117['disposition'] == 'queued_pending' and row_117['policy'] == 117 and 117 not in dispatched_policies
    assert row_118['disposition'] == 'queued_pending' and row_118['policy'] == 118 and 118 in dispatched_policies


def test_bounded_rolling_retention_reports_exact_ranges_and_eviction_reasons(tmp_path):
    """Exceeding count, byte, or segment caps rolls cleanly and reports exact evicted/retained ranges & reasons."""
    # 1) Count cap + segment rollover: max_decisions=4, max_segments=2 -> 11 decisions rolls 3 segments, keeps rows 5..11 and images 8..11.
    rec = EpisodeFrameTraceRecorder(
        tmp_path / 'count_roll', label='roll',
        max_decisions=4, max_decision_bytes=100_000, max_segments=2,
    )
    for i in range(1, 12):
        rec.enqueue_decision(
            frame_seq=i * 100, at_ms=i * 1000, decided_ms=i * 1000 + 200,
            policy=i, disposition='queued_pending', b64_jpeg=_make_b64_jpeg(f'c{i}'),
            decision_kind='drive', summary=f'step {i}',
            raw_drive=Drive(view='pan', keys=['w'], travel=True),
        )
    stats = rec.close(reason='normal')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    assert stats['status'] == 'closed'
    assert meta['files']['decisions_segments'] == ['decisions.0002.jsonl', 'decisions.0003.jsonl']
    assert not (rec.dir / 'decisions.jsonl').exists()

    dm = meta['decisions']
    assert dm['received'] == 11 and dm['written'] == 11
    assert dm['retained_rows'] == 7 and dm['evicted_rows'] == 4 and dm['evicted_segments'] == 1
    assert dm['evicted_rows_range'] == {
        'first_index': 1, 'last_index': 4, 'first_frame': 100, 'last_frame': 400, 'first_at_ms': 1000, 'last_at_ms': 4000,
    }
    assert dm['retained_rows_range'] == {
        'first_index': 5, 'last_index': 11, 'first_frame': 500, 'last_frame': 1100, 'first_at_ms': 5000, 'last_at_ms': 11000,
    }
    assert dm['retained_images'] == 4 and dm['evicted_images'] == 7
    assert dm['evicted_images_range'] == {
        'first_index': 1, 'last_index': 7, 'first_frame': 100, 'last_frame': 700, 'first_at_ms': 1000, 'last_at_ms': 7000,
    }
    assert dm['retained_images_range'] == {
        'first_index': 8, 'last_index': 11, 'first_frame': 800, 'last_frame': 1100, 'first_at_ms': 8000, 'last_at_ms': 11000,
    }
    assert dm['missing_reasons']['evicted_rows_max_segments'] == 4
    assert dm['missing_reasons']['evicted_images_max_count'] == 7
    assert dm['missing_reasons']['evicted_images_max_bytes'] == 0
    assert len(list((rec.dir / 'decision_images').iterdir())) == 4
    # Direct second-half lookup via segments metadata works for frame 1100 and confirms image on disk!
    row11 = _find_decision_by_frame(rec.dir, meta, 1100)
    assert row11 is not None and row11['index'] == 11 and (rec.dir / row11['image']).exists()
    # Earlier retained row (#5) exists in decisions.0002.jsonl, while its image is outside retained_images_range (evicted_images_max_count).
    row5 = _find_decision_by_frame(rec.dir, meta, 500)
    assert row5 is not None and not (rec.dir / row5['image']).exists()

    # 2) Byte cap eviction: each JPEG is 30 bytes, max_decision_bytes=70 -> max 2 JPEGs fit even when max_decisions=10.
    jpg30 = _make_jpeg_bytes('b', pad=19)
    assert len(jpg30) == 30
    b_rec = EpisodeFrameTraceRecorder(
        tmp_path / 'byte_roll', label='bytes',
        max_decisions=10, max_decision_bytes=70, max_segments=2,
    )
    for i in range(1, 6):
        b_rec.enqueue_decision(
            frame_seq=i * 10, at_ms=i * 100, decision_kind='drive', summary=f'b{i}',
            jpeg_bytes=jpg30,
        )
    b_stats = b_rec.close(reason='normal')
    b_meta = json.loads((b_rec.dir / 'meta.json').read_text(encoding='utf-8'))
    bm = b_meta['decisions']
    assert b_stats['status'] == 'closed'
    assert bm['retained_images'] == 2 and bm['retained_image_bytes'] == 60 <= 70
    assert bm['evicted_images'] == 3 and bm['evicted_image_bytes'] == 90
    assert bm['missing_reasons']['evicted_images_max_bytes'] == 3
    assert bm['missing_reasons']['evicted_images_max_count'] == 0
    assert bm['evicted_images_range']['first_index'] == 1 and bm['evicted_images_range']['last_index'] == 3
    assert bm['retained_images_range']['first_index'] == 4 and bm['retained_images_range']['last_index'] == 5


def test_errors_missing_inputs_backpressure_and_no_false_written_reports(tmp_path, monkeypatch):
    """Never silently swallow corrupt base64, write failures, or row failures; never falsely report written."""
    # 1) Missing input, capped oversized JPEG, and corrupt base64.
    rec = EpisodeFrameTraceRecorder(tmp_path / 'statuses', label='st', max_decisions=10, max_decision_bytes=64)
    rec.enqueue_decision(frame_seq=1, at_ms=10, decision_kind='drive', summary='empty', b64_jpeg='')
    rec.enqueue_decision(frame_seq=2, at_ms=20, decision_kind='drive', summary='none', b64_jpeg=None)
    rec.enqueue_decision(frame_seq=3, at_ms=30, decision_kind='drive', summary='oversize', jpeg_bytes=b'\xff\xd8' + b'Z' * 100)
    rec.enqueue_decision(frame_seq=4, at_ms=40, decision_kind='drive', summary='corrupt', b64_jpeg='!!!not-base64!!!')
    st = rec.close(reason='normal')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    rows = _read_all_decisions(rec.dir, meta)
    assert [r['image_status'] for r in rows] == ['missing', 'missing', 'capped_bytes', 'decode_error']
    assert all(r['image'] is None for r in rows)
    assert 'image_error' in rows[3]
    assert st['status'] == 'error' and st['counts']['write_errors'] == 1
    assert st['counts']['decode_error_decision_jpegs'] == 1
    assert meta['decisions']['missing_reasons']['image_missing_input'] == 2
    assert meta['decisions']['missing_reasons']['image_capped_bytes'] == 1
    assert meta['decisions']['missing_reasons']['image_decode_error'] == 1
    # Post-close enqueue is explicitly rejected & counted.
    assert rec.enqueue_decision(frame_seq=5, at_ms=50, decision_kind='drive', summary='late', b64_jpeg=_make_b64_jpeg('5')) is False
    after_stats = rec.stats()
    assert after_stats['counts']['dropped_after_close'] == 1
    assert after_stats['decisions']['missing_reasons']['dropped_after_close'] == 1

    # 2) JPEG disk write failure -> image=None, image_status='write_error', status='error'.
    img_err = EpisodeFrameTraceRecorder(tmp_path / 'img_err', label='ierr')
    orig_wb = Path.write_bytes
    monkeypatch.setattr(
        Path, 'write_bytes',
        lambda self, data: (_ for _ in ()).throw(OSError('disk full')) if self.parent.name == 'decision_images' else orig_wb(self, data),
    )
    img_err.enqueue_decision(frame_seq=10, at_ms=100, decision_kind='drive', summary='fail img', b64_jpeg=_make_b64_jpeg('10'))
    ist = img_err.close(reason='normal')
    imeta = json.loads((img_err.dir / 'meta.json').read_text(encoding='utf-8'))
    irows = _read_all_decisions(img_err.dir, imeta)
    assert ist['status'] == 'error' and ist['counts']['write_errors'] >= 1
    assert irows[0]['image'] is None and irows[0]['image_status'] == 'write_error' and 'disk full' in irows[0]['image_error']
    assert imeta['decisions']['missing_reasons']['image_write_error'] == 1
    monkeypatch.undo()

    # 3) decisions.jsonl row write failure -> NOT counted as written, JPEG rolled back cleanly, status='error'.
    row_err = EpisodeFrameTraceRecorder(tmp_path / 'row_err', label='rerr')
    orig_write_row = row_err._decisions._stream._log.write_row
    calls = [0]

    def fail_first_row(row):
        calls[0] += 1
        if calls[0] == 1:
            raise OSError('jsonl full')
        return orig_write_row(row)

    monkeypatch.setattr(row_err._decisions._stream._log, 'write_row', fail_first_row)
    row_err.enqueue_decision(frame_seq=11, at_ms=110, decision_kind='drive', summary='fail row', b64_jpeg=_make_b64_jpeg('11'))
    row_err.enqueue_decision(frame_seq=12, at_ms=120, decision_kind='drive', summary='ok row', b64_jpeg=_make_b64_jpeg('12'))
    rst = row_err.close(reason='normal')
    rmeta = json.loads((row_err.dir / 'meta.json').read_text(encoding='utf-8'))
    rrows = _read_all_decisions(row_err.dir, rmeta)
    assert rst['status'] == 'error' and rst['counts']['decisions_received'] == 2 and rst['counts']['decisions_written'] == 1
    assert rst['counts']['retained_decision_jpegs'] == 1
    assert rmeta['decisions']['missing_reasons']['row_write_error'] == 1
    assert len(rrows) == 1 and rrows[0]['frame'] == 12
    # Orphan JPEG from failed row 11 was rolled back cleanly!
    disk_imgs = [p.name for p in (row_err.dir / 'decision_images').iterdir()]
    assert len(disk_imgs) == 1 and 'f000012_' in disk_imgs[0]

    # 4) Dedicated decision queue isolates decisions from edge bursts & stays strictly non-blocking under stall.
    gate, entered = threading.Event(), threading.Event()
    bp = EpisodeFrameTraceRecorder(tmp_path / 'bp', label='bp', queue_size=2, decision_queue_size=2)
    orig_wd = bp._write_decision

    def slow_wd(item):
        entered.set()
        gate.wait(timeout=3.0)
        return orig_wd(item)

    monkeypatch.setattr(bp, '_write_decision', slow_wd)
    try:
        assert bp.enqueue_decision(frame_seq=1, at_ms=10, decision_kind='drive', summary='d1', b64_jpeg=_make_b64_jpeg('1')) is True
        assert entered.wait(timeout=2.0)
        # Flood shared sample/edge queue beyond queue_size=2 first!
        for k in range(6):
            bp.enqueue_edge(Edge(20 + k, 1, 'w', True, 0, 0, None, False, 'keys'))
        # Decision queue still has its full 2 slots available despite edge saturation, and never blocks!
        t0 = perf_counter()
        res = [
            bp.enqueue_decision(frame_seq=2 + i, at_ms=20 + i * 10, decision_kind='drive', summary=f'd{i}', b64_jpeg=_make_b64_jpeg(f'{i}'))
            for i in range(5)
        ]
        assert (perf_counter() - t0) * 1000 < 100.0
        assert res == [True, True, False, False, False]
    finally:
        gate.set()
    _wait_until(lambda: not bp._decisions.queue)
    assert bp.enqueue_decision(frame_seq=99, at_ms=990, decision_kind='drive', summary='after', b64_jpeg=_make_b64_jpeg('99')) is True
    bp_stats = bp.close(reason='normal')
    bp_meta = json.loads((bp.dir / 'meta.json').read_text(encoding='utf-8'))
    bp_rows = _read_all_decisions(bp.dir, bp_meta)
    assert bp_stats['counts']['decisions_received'] == 7
    assert bp_stats['counts']['decisions_written'] == 4
    assert bp_stats['counts']['dropped_decisions'] == 3
    assert bp_rows[-1]['dropped_before'] == 3
    assert bp_meta['decisions']['missing_reasons']['dropped_backpressure'] == 3


def test_cleanup_prunes_owned_decision_traces_and_refuses_tainted_decision_images(tmp_path):
    """Ownership-verified rotation prunes finished decision traces (incl. large frame IDs) and refuses unmanaged files."""
    # Pre-populate non-traced LiveFrameRecorder under frames/ -> must survive!
    live = LiveFrameRecorder(tmp_path, label='plain')
    assert live.dir is not None and live.dir.exists()

    # 1) Owned closed trace with rolled decision segments & large frame/ms IDs -> cleanly pruned!
    old = EpisodeFrameTraceRecorder(tmp_path, label='old', max_decisions=2, max_segments=2, max_trace_dirs=4)
    old_dir = old.dir
    for idx in range(1, 5):
        old.enqueue_decision(
            frame_seq=1_234_560 + idx, at_ms=123_456_780 + idx,
            decision_kind='drive', summary=f'big {idx}', b64_jpeg=_make_b64_jpeg(f'big{idx}'),
        )
    assert old.close()['status'] == 'closed'
    assert (old_dir / 'decisions.0002.jsonl').exists()
    assert any(p.name.startswith('d000004_f1234564_') for p in (old_dir / 'decision_images').iterdir())

    # 2) Tainted trace with unmanaged file inside decision_images/ -> MUST NOT be deleted!
    tainted = EpisodeFrameTraceRecorder(tmp_path, label='tainted', max_trace_dirs=4)
    tainted_dir = tainted.dir
    tainted.enqueue_decision(frame_seq=1, at_ms=10, decision_kind='drive', summary='ok', b64_jpeg=_make_b64_jpeg('ok'))
    assert tainted.close()['status'] == 'closed'
    unmanaged = tainted_dir / 'decision_images' / 'family.jpg'
    unmanaged.write_bytes(b'keep me')

    # 3) Active trace -> MUST NOT be deleted!
    active = EpisodeFrameTraceRecorder(tmp_path, label='active', max_trace_dirs=4)
    active_dir = active.dir

    # New recorder with max_trace_dirs=1 prunes ONLY the clean closed `old` dir!
    cur = EpisodeFrameTraceRecorder(tmp_path, label='cur', max_trace_dirs=1)
    assert cur.close()['status'] == 'closed'
    assert active.close()['status'] == 'closed'

    assert not old_dir.exists()
    assert tainted_dir.exists() and unmanaged.read_bytes() == b'keep me'
    assert active_dir.exists()
    assert cur.dir.exists()
    assert live.dir.exists()


def test_live_plan_wiring_normal_mode_unchanged_and_trace_mode_unified_beyond_60(tmp_path, monkeypatch):
    """trace_frames=False keeps LiveFrameRecorder capped at 60; trace_frames=True unifies into frame_traces past 60."""
    from src.computer_use.realtime import drive_vision

    app_id = 'c' * 64
    profile = tmp_path / 'profile' / 'anchor'
    profile.parent.mkdir(parents=True, exist_ok=True)
    archive = Archive(profile, app_id)
    run_root = archive.path.parent.parent / 'runs' / app_id

    from src.computer_use.realtime.action_space import TrackerConfig
    scope = NS(area=Box(x=0, y=0, width=1280, height=720), controls=('w', 'move_relative'),
               threshold=0.8, tracker=TrackerConfig())
    view = NS(scope=scope, live_evidence=lambda *a: None)
    backend = NS(reflex_device=lambda w, o: NS(limit_pointer=lambda a: None, check=lambda: None))
    bindings = NS(updates=[], directions=lambda c: None, digest=lambda c: [], report=lambda *a: {'updates': []})

    monkeypatch.setattr(drive_vision, 'DriveDetector', lambda obs, sc: NS(
        panorama=NS(estimate=None), prepare=lambda f, d, catalog=None: None, publish=lambda g, p: None,
    ))
    monkeypatch.setattr(live_session.reflex, 'WgcStream', lambda w, o: NS(max_frame_age=0.2, stats=lambda: {}))

    def run_synthetic_round(*, trace_frames: bool, total_decisions: int, exhaust_budget: bool = False):
        attempt = Attempt(LearningOptions(trace_frames=trace_frames), Strategy(), bindings, archive=archive)
        budget = total_decisions if exhaust_budget else total_decisions + 5
        plan = LivePlan(view, None, 'goal', '', budget, [], None)
        plan.attempt = attempt

        step = [0]

        def next_frame(engine, previous):
            step[0] += 1
            n = step[0]
            f = NS(seq=n * 10 + 1, captured=engine.origin + n * 0.5, pixels=None)
            st = {'dispatched': ['w'], 'relative_counts': [0, 0], 'held': ['w'], 'stuck': False}
            return f, threading.Event(), st, None

        def observe(frame, state, motion, sweep):
            return NS(images=[('evidence', 'image/jpeg', _make_b64_jpeg(f'seq{frame.seq}'))], motion=None, measuring=False, controls=('w',))

        plan.observations = NS(
            sweep=[], attempts=[], capture_intervals_ms=[], journal_wait_ms=[],
            next_frame=next_frame, observe=observe, describe=lambda f, s, inf: 'desc',
        )

        def decide_live(**kwargs):
            n = step[0]
            if n % 16 == 0:
                sleep(0.005)
            if not exhaust_budget and n == total_decisions - 1:
                return Decision(kind='maintain', summary=f'hold {n}')
            if not exhaust_budget and n == total_decisions:
                return Decision(kind='done', summary=f'finished {n}')
            return Decision(kind='drive', summary=f'move {n}', drive=Drive(view='pan', keys=['w'], travel=True))

        plan.client = NS(decide_live=decide_live)

        class DrivingStubEngine:
            def __init__(self):
                self.condition = threading.Condition()
                self.cancel = threading.Event()
                self.awaiting_foreground = False
                self.origin = 100.0
                self.token = NS(reason='review_complete', trigger=lambda r: None)
                self.errors, self.remaining_workers = [], []
                self.expired_evaluations = self.probe_skips = 0
                self.feedback = NS(stats=lambda: {'evaluated': 1, 'evaluated_fps': 30.0})
                self.scheduler = NS(
                    held=False, short=None, drive=None, policy_combat=False, pending=None, pending_source=None,
                    pending_observed_ms=0, pending_obs_dependency=None, take_over_frame=None, measured_chunk=None,
                    reviews_discarded=0, reactions=NS(gauge_fired=False),
                    visual=NS(clear_review=lambda ev: None, expired=lambda *a, **kw: None, superseded_by=None),
                    stats=lambda: {'policies': total_decisions},
                )
                self.latest_frame = NS(seq=9999)

            def diagnostics(self):
                return {'ok': True}

            def execute(self, window, monitor, device, stream, detector, ref, make_sched, *, workers=(), **kw):
                for name, fn in workers:
                    if name == 'game-review':
                        fn()
                return {'input_events': [{'source': 'agent'}]}

        monkeypatch.setattr(live_session, 'ReflexEngine', lambda *a, **kw: DrivingStubEngine())
        monkeypatch.setattr(attempt, 'prompt', lambda *a, **kw: ('', {}))
        monkeypatch.setattr(attempt, 'resolve', lambda dec, drv, *a, **kw: (drv, None))
        monkeypatch.setattr(attempt, 'commit', lambda *a, **kw: None)
        res = plan.execute(backend, {}, {}, None, threading.Event())
        return plan, res

    # 1) Normal mode (trace_frames=False): LiveFrameRecorder writes under frames/, capped at 60; no frame_traces/ created.
    plan_off, res_off = run_synthetic_round(trace_frames=False, total_decisions=65)
    assert plan_off.failure is None, repr(plan_off.failure)
    assert plan_off.recorder is not None and plan_off.recorder.dir is not None
    assert not (run_root / 'frame_traces').exists()
    off_idx = json.loads((plan_off.recorder.dir / 'index.json').read_text(encoding='utf-8'))
    assert len(off_idx['frames']) == MAX_FRAMES_PER_ROUND == 60
    assert 'frame_trace' not in res_off['reflex']['perception']

    # 2) Traced mode (trace_frames=True): NO duplicate LiveFrameRecorder, ALL 68 decisions (incl. #61..#68, maintain, done) in frame_traces!
    frames_before = set((run_root / 'frames').iterdir())
    plan_on, res_on = run_synthetic_round(trace_frames=True, total_decisions=68)
    assert plan_on.recorder is None
    assert set((run_root / 'frames').iterdir()) == frames_before  # Zero duplicate frames/ dir created!
    ft = res_on['reflex']['perception']['frame_trace']
    assert ft['status'] == 'closed' and ft['counts']['decisions_written'] == 68 and ft['counts']['retained_decision_jpegs'] == 68
    trace_dir = Path(ft['dir'])
    meta = json.loads((trace_dir / 'meta.json').read_text(encoding='utf-8'))
    rows = _read_all_decisions(trace_dir, meta)
    assert len(rows) == 68
    assert rows[60]['index'] == 61 and rows[60]['frame'] == 611 and rows[60]['policy'] == 61 and rows[60]['disposition'] == 'queued_pending'
    assert (trace_dir / rows[60]['image']).read_bytes() == _make_jpeg_bytes('seq611')
    assert rows[66]['kind'] == 'maintain' and rows[66]['policy'] is None and rows[66]['disposition'] == 'maintain'
    assert rows[67]['kind'] == 'done' and rows[67]['policy'] is None and rows[67]['disposition'] == 'terminal'
    assert (trace_dir / rows[67]['image']).read_bytes() == _make_jpeg_bytes('seq681')

    # Verify handoff summary surfaces decisions_written & retained_decision_jpegs cleanly.
    lt = local_timing(res_on['reflex'])
    out = handoff({
        'status': 'completed', 'trace': [], 'assistance': {},
        'learning': {
            'loaded': {'application': app_id},
            'rounds': [{'round': 1, 'status': 'completed', 'local_timing': lt, 'bindings': {'updates': []}, 'selections': []}],
        },
    }, archive.path.parent.parent)
    ft_summary = out['learning']['rounds'][0]['frame_trace']
    assert ft_summary['counts']['decisions_written'] == 68
    assert ft_summary['counts']['retained_decision_jpegs'] == 68

    # 3) Budget-exhausted final drive decision records disposition='budget_exhausted' and policy=None.
    _, res_ex = run_synthetic_round(trace_frames=True, total_decisions=3, exhaust_budget=True)
    ex_dir = Path(res_ex['reflex']['perception']['frame_trace']['dir'])
    ex_meta = json.loads((ex_dir / 'meta.json').read_text(encoding='utf-8'))
    ex_rows = _read_all_decisions(ex_dir, ex_meta)
    assert [(r['policy'], r['disposition']) for r in ex_rows] == [
        (1, 'queued_pending'), (2, 'queued_pending'), (None, 'budget_exhausted'),
    ]
