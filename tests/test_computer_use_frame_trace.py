"""Headless, timeout-guarded regression tests for opt-in Episode frame & input-edge diagnostics."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import threading
from time import perf_counter, sleep
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor import runtime
from src.computer_use.fast_actor.learning import frame_trace as ft_mod
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.frame_trace import (
    EpisodeFrameTraceRecorder,
    MAX_TRACE_DIRS,
    SCHEMA_VERSION,
    TRACE_OWNER,
    attach_episode_trace,
)
from src.computer_use.fast_actor.learning.receipt import handoff, local_timing
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Edge, Sample, SceneState
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.live_diagnostics import LiveFrameRecorder
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.fast_actor.model_routing import learning_options
from src.computer_use.realtime.anticipation import Prediction
from src.computer_use.realtime.bar_state import BarReading
from src.computer_use.realtime.color_cues import ColorProbe, Presence
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.policy import Box
from src.computer_use.realtime.resource_signal import Loss, Resource
from src.computer_use.realtime.trajectory import Motion
from src.computer_use_settings import ComputerUseSettings, FILENAME
from src.config_loader import ConfigLoader


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        if predicate():
            return
        sleep(0.01)
    raise AssertionError('Condition not met before timeout.')


def _bounded_call(fn, *, limit_sec: float = 1.5):
    """Execute fn in a worker thread with a hard timeout so a deadlock fails fast instead of hanging pytest."""
    box: dict[str, object] = {}

    def target():
        try:
            box['value'] = fn()
        except BaseException as exc:  # pragma: no cover - surfaced below
            box['error'] = exc

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout=limit_sec)
    assert not t.is_alive(), f'Call exceeded bounded timeout of {limit_sec}s (possible deadlock).'
    if 'error' in box:
        raise box['error']  # type: ignore[misc]
    return box.get('value')


def _make_bar_frame(fill_fraction: float, size: tuple[int, int] = (160, 90)) -> np.ndarray:
    w, h = size
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[4:20, 4:20] = (20, 230, 20)  # Green marker box (hue 120 deg)
    filled = max(0, min(100, round(100 * fill_fraction)))
    if filled > 0:
        img[4:20, 28:28 + filled] = (20, 20, 230)  # Red left-filled bar (hue 0 deg)
    return img


def _make_resource() -> Resource:
    return Resource(
        name='hp',
        bar=ColorProbe(region=Box(x=28, y=4, width=100, height=16), hue=0, pattern='left_bar', tolerance=20),
        marker=Presence(region=Box(x=4, y=4, width=16, height=16), hue=120, tolerance=20, min_fraction=0.5),
        min_loss=0.1,
    )


def _encode_jpeg(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    return buf.tobytes()


def test_trace_frames_tool_schema_and_per_task_settings_merge(tmp_path, monkeypatch):
    from functions.computer_use_tools import start_desktop_task, start_desktop_task_declaration

    learning_props = start_desktop_task_declaration['function']['parameters']['properties']['learning']['properties']
    assert 'trace_frames' in learning_props
    assert learning_props['trace_frames']['type'] == 'boolean'
    assert learning_props['trace_frames']['default'] is False
    # No global trace_frames knob in ComputerUseSettings (strictly per-task opt-in).
    assert 'trace_frames' not in ComputerUseSettings.model_fields

    settings = ComputerUseSettings(auto_learn=True, rounds=6, round_sec=90)
    merged_default = learning_options(settings, None, live=True)
    assert merged_default.rounds == 6 and merged_default.round_sec == 90 and merged_default.trace_frames is False
    merged_opt_in = learning_options(settings, {'trace_frames': True}, live=True)
    assert merged_opt_in.rounds == 6 and merged_opt_in.round_sec == 90 and merged_opt_in.trace_frames is True
    with pytest.raises(Exception):
        learning_options(settings, {'trace_frames': 'true'}, live=True)

    # Real start_desktop_task -> dispatch_fast_task -> Campaign options chain without device I/O.
    config = tmp_path / 'config'
    config.mkdir()
    provider = config / 'modelProvider.json'
    provider.write_text('{"providers": {}}', encoding='utf-8')
    monkeypatch.setenv(ConfigLoader.CONFIG_PATH_ENV, str(provider))
    (config / FILENAME).write_text(
        json.dumps({'complex_mission': True, 'director': {'source': 'actor'}, 'auto_learn': True,
                    'rounds': 5, 'enable_hud': False, 'use_websocket': False}),
        encoding='utf-8',
    )

    seen_options: list[LearningOptions] = []

    class FakeActor:
        def __init__(self, service, client, config):
            self.live_memory = object()

        def run(self, **kwargs):
            return NS(interrupt_reason=None, to_tool_payload=lambda: {'status': 'completed'})

    class FakeCampaign:
        def __init__(self, options, *args):
            seen_options.append(options)
            self.bindings = NS(application='test')
            self.rounds, self.cancel, self.stop, self.archive = [], None, None, NS(path=None)

        def prepare(self, *args, **kwargs):
            pass

        def complete(self, *args):
            self.stop = 'completed'

        def payload(self):
            return {'stop': self.stop, 'rounds': []}

    monkeypatch.setattr(ConfigLoader, 'get_provider_config', lambda _, key: {'identity': key})
    monkeypatch.setattr(runtime, 'current_tool_task', lambda: object())
    monkeypatch.setattr(runtime, 'get_service', lambda: object())
    monkeypatch.setattr(runtime, '_resolve_gameplay', lambda **kw: (
        NS(live=True, tracker=kw['tracker'], controls=kw['controls']), ''))
    monkeypatch.setattr(runtime, 'owner_for_agent', lambda _: 'test')
    monkeypatch.setattr(runtime, 'FastDesktopActor', FakeActor)
    monkeypatch.setattr(runtime, 'Campaign', FakeCampaign)
    monkeypatch.setattr(runtime, 'profile_folder', lambda agent: config)
    monkeypatch.setattr(runtime, 'report_tool_progress', lambda *a, **kw: None)
    agent = NS(provider_name='outer', config={'model': 'chat'})

    res_default = json.loads(start_desktop_task('test', controls=['w'], agent=agent))
    assert res_default['status'] == 'completed', res_default
    assert res_default['computer_use']['game_controls'] == ['w']
    assert seen_options[-1].rounds == 5 and seen_options[-1].trace_frames is False

    res_opt_in = json.loads(start_desktop_task('test', controls=['w'], learning={'trace_frames': True}, agent=agent))
    assert res_opt_in['status'] == 'completed', res_opt_in
    assert seen_options[-1].rounds == 5 and seen_options[-1].trace_frames is True


def test_close_bounded_across_no_root_init_error_duplicate_writer_crash_and_timeout(tmp_path, monkeypatch):
    # 1) R(None, label='no_root').close() and repeated close must never deadlock.
    no_root = EpisodeFrameTraceRecorder(None, label='no_root')
    s1 = _bounded_call(no_root.close)
    s2 = _bounded_call(no_root.close)
    assert s1 == s2 and s1['status'] == 'unavailable' and s1['last_error'] == 'no_run_root'

    # 2) Init error (run_root is a regular file) must report error and close boundedly without masking failure.
    file_as_root = tmp_path / 'not_a_dir'
    file_as_root.write_text('occupied', encoding='utf-8')
    bad = EpisodeFrameTraceRecorder(file_as_root, label='bad')
    bad_stats = _bounded_call(bad.close)
    assert bad_stats['status'] == 'error' and bad_stats['counts']['write_errors'] >= 1 and bad_stats['last_error']
    assert _bounded_call(bad.close) == bad_stats

    # 3) Normal instance: first close + second close both bounded & idempotent.
    normal = EpisodeFrameTraceRecorder(tmp_path / 'norm', label='ok')
    normal.enqueue_edge(Edge(10, 1, 'w', True, 0, 0, None, False, 'keys'))
    c1 = _bounded_call(normal.close)
    c2 = _bounded_call(normal.close)
    assert c1 == c2 and c1['status'] == 'closed' and c1['counts']['edges_written'] == 1

    # 4) Unexpected exception inside writer thread -> writer catches, closes handles, marks error (never reports closed!).
    crashed = EpisodeFrameTraceRecorder(tmp_path / 'crash', label='boom')
    monkeypatch.setattr(crashed, '_write_batch', lambda _batch: (_ for _ in ()).throw(RuntimeError('writer boom')))
    crashed.enqueue_edge(Edge(10, 1, 'w', True, 0, 0, None, False, 'keys'))
    _wait_until(lambda: crashed._writer_done.is_set())
    # Post-crash enqueue must drop explicitly instead of queuing into a dead writer.
    assert crashed.enqueue_edge(Edge(20, 1, 'w', False, 0, 0, None, False, 'keys')) is False
    crash_stats = _bounded_call(crashed.close)
    assert crash_stats['status'] == 'error'
    assert crash_stats['counts']['write_errors'] >= 1
    assert 'writer boom' in (crash_stats['last_error'] or '')
    assert json.loads((crashed.dir / 'meta.json').read_text(encoding='utf-8'))['status'] == 'error'

    # 5) Blocked writer drain timeout -> bounded close returns error, drops leftover queue, writer exits safely when unblocked.
    gate = threading.Event()
    entered = threading.Event()
    slow = EpisodeFrameTraceRecorder(tmp_path / 'slow', label='hang', queue_size=8)
    orig_write = slow._write_edge

    def blocked_edge(item):
        entered.set()
        gate.wait(timeout=3.0)
        return orig_write(item)

    monkeypatch.setattr(slow, '_write_edge', blocked_edge)
    try:
        slow.enqueue_edge(Edge(10, 1, 'w', True, 0, 0, None, False, 'keys'))
        assert entered.wait(timeout=2.0)
        slow.enqueue_edge(Edge(20, 1, 'w', False, 0, 0, None, False, 'keys'))
        t0 = perf_counter()
        to_stats = _bounded_call(lambda: slow.close(timeout_sec=0.12), limit_sec=1.5)
        assert perf_counter() - t0 < 1.2
        assert to_stats['status'] == 'error'
        assert to_stats['last_error'] == 'writer_drain_timeout'
        assert to_stats['counts']['dropped_edges'] >= 1
        slow_meta = json.loads((slow.dir / 'meta.json').read_text(encoding='utf-8'))
        assert slow_meta['status'] == 'error' and slow_meta['writer_active'] is True
        # Another startup on the same run_root with max_trace_dirs=1 MUST NOT prune a timed-out active-writer error session!
        peer = EpisodeFrameTraceRecorder(tmp_path / 'slow', label='peer', max_trace_dirs=1)
        _bounded_call(peer.close)
        assert slow.dir.exists() and (slow.dir / 'meta.json').exists()
    finally:
        gate.set()
    _wait_until(lambda: slow._writer_done.is_set())
    # Late unblocked writer must NOT overwrite finalized meta.json status='error'.
    assert json.loads((slow.dir / 'meta.json').read_text(encoding='utf-8'))['status'] == 'error'


def test_rotation_only_prunes_owned_closed_dirs_and_preserves_foreign_active_and_links(tmp_path, monkeypatch):
    # Pre-populate LiveFrameRecorder dirs under <run_root>/frames/
    live_dirs = [LiveFrameRecorder(tmp_path, label=f'l{i}').dir for i in range(3)]
    assert all(d is not None and d.exists() for d in live_dirs)

    traces_root = tmp_path / 'frame_traces'
    traces_root.mkdir(parents=True, exist_ok=True)

    # 1) Exact repro from review: foreign manual_notes/private.txt must NEVER be deleted!
    foreign_file = traces_root / 'manual_notes' / 'private.txt'
    foreign_file.parent.mkdir(parents=True)
    foreign_file.write_text('keep private notes', encoding='utf-8')

    # 2) Directory with unowned meta.json must NEVER be deleted!
    fake_meta_dir = traces_root / '20260101_000000_000_fake'
    fake_meta_dir.mkdir()
    (fake_meta_dir / 'meta.json').write_text(json.dumps({'owner': 'other', 'status': 'closed'}), encoding='utf-8')

    # 3) Owned closed dir that has an unexpected user file added inside it must NEVER be deleted!
    tainted = EpisodeFrameTraceRecorder(tmp_path, label='tainted', max_trace_dirs=10)
    tainted_dir = tainted.dir
    _bounded_call(tainted.close)
    (tainted_dir / 'user_comment.txt').write_text('do not delete', encoding='utf-8')

    # 4) Active in-use owned dir (status == 'recording') must NEVER be deleted!
    active = EpisodeFrameTraceRecorder(tmp_path, label='active', max_trace_dirs=10)
    active_dir = active.dir

    # 5) External owned closed dir linked into frame_traces via NTFS junction (or symlink) must NEVER be deleted!
    external_root = tmp_path / 'external_target'
    ext_rec = EpisodeFrameTraceRecorder(external_root, label='ext', max_trace_dirs=4)
    ext_dir = ext_rec.dir
    _bounded_call(ext_rec.close)
    link_dir = traces_root / '20260101_000001_000_linked'
    created_link = False
    if os.name == 'nt':
        proc = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link_dir), str(ext_dir)],
            capture_output=True, text=True, check=False,
        )
        created_link = proc.returncode == 0
    if not created_link:
        try:
            os.symlink(ext_dir, link_dir, target_is_directory=True)
            created_link = True
        except OSError:
            created_link = False

    # 6) Create two genuine closed owned trace dirs, then start probe with max_trace_dirs=1.
    old1 = EpisodeFrameTraceRecorder(tmp_path, label='old1', max_trace_dirs=10)
    old1_dir = old1.dir
    _bounded_call(old1.close)
    old2 = EpisodeFrameTraceRecorder(tmp_path, label='old2', max_trace_dirs=10)
    old2_dir = old2.dir
    _bounded_call(old2.close)

    probe = EpisodeFrameTraceRecorder(tmp_path, label='probe', max_trace_dirs=1)
    probe_dir = probe.dir
    _bounded_call(probe.close)
    _bounded_call(active.close)

    # Foreign, unowned, tainted, active, linked+external, and frames/ MUST all survive!
    assert foreign_file.exists() and foreign_file.read_text(encoding='utf-8') == 'keep private notes'
    assert fake_meta_dir.exists()
    assert tainted_dir.exists() and (tainted_dir / 'user_comment.txt').exists()
    assert active_dir.exists()
    if created_link:
        assert link_dir.exists() and ext_dir.exists() and (ext_dir / 'meta.json').exists()
    assert all(d.exists() for d in live_dirs)
    # Only the two genuine closed owned stale dirs were pruned; probe survives.
    assert not old1_dir.exists() and not old2_dir.exists()
    assert probe_dir.exists()

    # 7) Explicit prune failure reporting (no ignore_errors swallowing!).
    fail_root = tmp_path / 'prune_err'
    r_old = EpisodeFrameTraceRecorder(fail_root, label='stale', max_trace_dirs=4)
    _bounded_call(r_old.close)
    monkeypatch.setattr(
        'src.computer_use.fast_actor.learning.frame_trace_storage.safe_remove_owned_trace_dir',
        lambda p: (_ for _ in ()).throw(PermissionError('locked by reader')),
    )
    r_new = EpisodeFrameTraceRecorder(fail_root, label='cur', max_trace_dirs=1)
    st = _bounded_call(r_new.close)
    assert st['counts']['prune_errors'] == 1
    assert any('locked by reader' in msg for msg in st.get('prune_errors', ()))


def test_rotation_rejects_unmanaged_images_allows_long_frame_names_and_blocks_junction_root(tmp_path):
    from src.computer_use.fast_actor.learning.frame_trace_storage import prune_owned_trace_dirs

    # 1) Exact repro from second review: images/family.jpg (and other non-matching f*.jpg names) must NEVER be deleted!
    for bad_name in ('family.jpg', 'f123.jpg', 'f000001_abc.jpg'):
        sub = tmp_path / f'case_{bad_name}'
        q = EpisodeFrameTraceRecorder(sub, label='probe', max_trace_dirs=1)
        _bounded_call(q.close)
        unmanaged = q.dir / 'images' / bad_name
        unmanaged.write_bytes(b'unmanaged')
        nxt = EpisodeFrameTraceRecorder(sub, label='new', max_trace_dirs=1)
        _bounded_call(nxt.close)
        assert unmanaged.exists() and unmanaged.read_bytes() == b'unmanaged'

    # 2) Valid long frame number & timestamp JPEG (f1234567_123456789.jpg) IS recognized as owned and cleanly pruned.
    long_root = tmp_path / 'long_frame_id'
    motion = Motion(None, ())
    r_long = EpisodeFrameTraceRecorder(long_root, label='longid', max_trace_dirs=2)
    r_long.enqueue_sample(SceneState(Sample(1_234_567, 123_456_789, 1, b'\xff\xd8\xff\xd9', 0.8, None, motion, 0), {}, (), None))
    _bounded_call(r_long.close)
    assert (r_long.dir / 'images' / 'f1234567_123456789.jpg').exists()
    r_next = EpisodeFrameTraceRecorder(long_root, label='next', max_trace_dirs=1)
    _bounded_call(r_next.close)
    assert not r_long.dir.exists() and r_next.dir.exists()

    # 3) frame_traces root itself being a Windows junction/reparse point (or symlink) must NOT be followed or pruned!
    target_run = tmp_path / 'real_target_run'
    real_old = EpisodeFrameTraceRecorder(target_run, label='keep_target', max_trace_dirs=4)
    _bounded_call(real_old.close)
    real_traces_root = target_run / 'frame_traces'

    linked_run = tmp_path / 'linked_run'
    linked_run.mkdir()
    linked_traces_root = linked_run / 'frame_traces'
    linked = False
    if os.name == 'nt':
        proc = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(linked_traces_root), str(real_traces_root)],
            capture_output=True, text=True, check=False,
        )
        linked = proc.returncode == 0
    if not linked:
        try:
            os.symlink(real_traces_root, linked_traces_root, target_is_directory=True)
            linked = True
        except OSError:
            linked = False
    assert linked, 'Test environment could not create directory junction or symlink.'

    errs = prune_owned_trace_dirs(linked_traces_root, linked_traces_root / 'dummy', 1)
    assert errs and 'reparse' in errs[0]
    assert real_old.dir.exists()

    blocked = EpisodeFrameTraceRecorder(linked_run, label='blocked', max_trace_dirs=1)
    b_stats = _bounded_call(blocked.close)
    assert blocked.dir is None and b_stats['status'] == 'error' and b_stats['counts']['write_errors'] >= 1
    assert real_old.dir.exists() and list(real_traces_root.iterdir()) == [real_old.dir]


def test_long_round_rolling_retention_preserves_later_combat_evidence_within_bounds(tmp_path, monkeypatch):
    rec = EpisodeFrameTraceRecorder(
        tmp_path, label='long', max_frames=3, max_bytes=90, max_edges=3, max_segments=2,
    )
    motion = Motion(None, ())
    jpg = lambda tag: b'\xff\xd8' + tag.encode('ascii') * 23  # 25 bytes each -> max 3 JPEGs (75 <= 90 bytes)

    pred = Prediction(rule=2, frame=8, at_ms=320, score=0.91, center=(0.5, 0.5))
    fc = Forecast(move=1, frame=6, ms=240, contact_ms=480, score=0.89, tempo=1.0, validated=True, source='prefix')
    loss = Loss(frame=4, at_ms=160, confirmed_ms=160, before=0.9, after=0.5)

    # Early routine frames (1..3) fill budget; later combat frames (4=loss, 6=forecast, 8=prediction) arrive with routine frames between.
    rec.enqueue_sample(SceneState(Sample(1, 40, 1, jpg('1'), 0.9, None, motion, 0), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(2, 80, 1, jpg('2'), 0.9, None, motion, 0), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(3, 120, 1, jpg('3'), 0.9, None, motion, 0), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(4, 160, 1, jpg('4'), 0.5, loss, motion, 0), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(5, 200, 1, jpg('5'), 0.5, None, motion, 0), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(6, 240, 1, jpg('6'), 0.5, None, motion, 0), {}, (), fc))
    rec.enqueue_sample(SceneState(Sample(7, 280, 1, jpg('7'), 0.5, None, motion, 0), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(8, 320, 1, jpg('8'), 0.5, None, motion, 0), {}, (pred,), None),
                       trials={'opportunity': {'frame': 8, 'status': 'scheduled', 'lead_ms': 140}})
    # Missing JPEG + single oversized JPEG (> max_bytes=90) do not halt later metadata recording.
    rec.enqueue_sample(SceneState(Sample(9, 360, 1, b'', 0.5, None, motion, 0), {}, (), None))
    rec.enqueue_sample(SceneState(Sample(10, 400, 1, b'\xff\xd8' + b'X' * 120, 0.5, None, motion, 0), {}, (), None))

    # 8 edges across multiple segments -> rolls inputs.jsonl -> inputs.0002.jsonl -> inputs.0003.jsonl.
    for i in range(8):
        rec.enqueue_edge(Edge(40 + i * 40, 1, 'mouse_right' if i >= 5 else 'w', i % 2 == 0, 0, 0, None, False, 'keys'))

    stats = _bounded_call(lambda: rec.close(inputs_truncated=True))
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    assert stats['status'] == 'closed'
    assert meta['owner'] == TRACE_OWNER and meta['schema_version'] == SCHEMA_VERSION
    assert stats['counts']['frames_written'] == 10
    assert stats['counts']['edges_written'] == 8
    assert stats['counts']['retained_jpegs'] == 3 and stats['counts']['retained_jpeg_bytes'] <= 90
    assert stats['counts']['evicted_jpegs'] == 5  # routine frames 1,2,3,5,7 evicted!
    assert stats['counts']['missing_jpegs'] == 1
    assert stats['counts']['capped_jpegs'] == 1
    assert stats['counts']['evicted_frame_segments'] >= 2
    assert stats['counts']['evicted_edge_segments'] >= 1
    assert stats['counts']['inputs_truncated'] is True

    # All 3 combat-priority JPEGs (frames 4, 6, 8) survived on disk while all routine JPEGs were evicted!
    kept_imgs = sorted(p.name for p in (rec.dir / 'images').iterdir())
    assert kept_imgs == ['f000004_00000160.jpg', 'f000006_00000240.jpg', 'f000008_00000320.jpg']
    # Latest frame & input segments exist and contain the latest combat rows.
    assert len(meta['files']['frames_segments']) == 2
    assert len(meta['files']['inputs_segments']) == 2
    latest_frames = [
        json.loads(line)
        for seg in meta['files']['frames_segments']
        for line in (rec.dir / seg).read_text(encoding='utf-8').splitlines()
    ]
    assert [r['frame'] for r in latest_frames[-3:]] == [8, 9, 10]
    assert [r['image_status'] for r in latest_frames[-3:]] == ['ok', 'missing', 'capped_bytes']
    latest_edges = [
        json.loads(line)
        for seg in meta['files']['inputs_segments']
        for line in (rec.dir / seg).read_text(encoding='utf-8').splitlines()
    ]
    assert latest_edges[-1]['key'] == 'mouse_right' and latest_edges[-1]['ms'] == 320

    # JPEG write failure reports status='error' explicitly without crashing producer.
    err_rec = EpisodeFrameTraceRecorder(tmp_path / 'werr', label='err')
    orig_wb = Path.write_bytes
    monkeypatch.setattr(Path, 'write_bytes', lambda self, d: (_ for _ in ()).throw(OSError('disk full')) if self.suffix == '.jpg' else orig_wb(self, d))
    err_rec.enqueue_sample(SceneState(Sample(1, 10, 1, jpg('1'), 0.9, None, motion, 0), {}, (), None))
    err_st = _bounded_call(err_rec.close)
    assert err_st['status'] == 'error' and err_st['counts']['write_errors'] >= 1
    assert 'disk full' in (err_st['last_error'] or '')


def test_episode_frame_trace_correlates_frames_edges_loss_trials_player_and_live_read(tmp_path):
    resource = _make_resource()
    episode = Episode((160, 90), resource, (), frozenset({7}), {'w', 'mouse_right', 'move_relative'})
    player = PlayerTimeline({'w', 'mouse_right', 'move_relative'})
    episode.player_trace = player
    recorder = EpisodeFrameTraceRecorder(
        tmp_path, label='r1', application='a' * 64, viewport=(160, 90), meta_flush_interval_sec=0.05,
    )
    episode.attach_trace(recorder)

    episode.short.publish(
        1, None,
        guard=GuardPlan(control='mouse_right', hold_ms=160, earliest_ms=260, latest_ms=80),
        allow_experiment=True, captured_ms=100,
    )
    episode.short.guard_journal.offer({
        'frame': 10, 'move': 3, 'policy': 1, 'status': 'scheduled',
        'plan_source': 'guard', 'control': 'mouse_right', 'lead_ms': 180, 'horizon_ms': 240,
    })
    player.sample({'available': True, 'truncated': False, 'events': []}, stamp=100)

    jpeg1 = _encode_jpeg(_make_bar_frame(0.9))
    bar_reading = BarReading(index=0, region=(28, 4, 100, 16), level=0.9, state='above', unavailable=())
    episode.sample(10, 100, _make_bar_frame(0.9), 1, jpeg=jpeg1, resources=(bar_reading,))

    reflex_event = {'frame': 10, 'reason': 'timed_guard', 'rule': 7, 'move': 3, 'sample_ms': 100}
    fake_reflex = NS(reason='timed_guard', event=reflex_event, chunk=NS(controls_used=lambda: {'mouse_right'}))
    episode.record(105, 1, 'w', True, 0, 0, None, origin='keys')
    episode.record(112, 1, '', False, 45, -6, None, origin='pan')
    episode.record(118, 1, 'mouse_right', True, 0, 0, fake_reflex, origin='reflex:timed_guard')
    episode.record(140, 1, 'mouse_right', False, 0, 0, fake_reflex)
    episode.record(145, 1, 'w', False, 0, 0, None, transferred=True)

    assert recorder.dir is not None
    frames_path, inputs_path, meta_path = recorder.dir / 'frames.jsonl', recorder.dir / 'inputs.jsonl', recorder.dir / 'meta.json'
    _wait_until(lambda: frames_path.exists() and len(frames_path.read_text(encoding='utf-8').splitlines()) >= 1)
    _wait_until(lambda: inputs_path.exists() and len(inputs_path.read_text(encoding='utf-8').splitlines()) >= 5)
    _wait_until(lambda: json.loads(meta_path.read_text(encoding='utf-8'))['counts']['frames_written'] >= 1)

    live_meta = json.loads(meta_path.read_text(encoding='utf-8'))
    assert live_meta['status'] == 'recording' and live_meta['owner'] == TRACE_OWNER
    live_frame = json.loads(frames_path.read_text(encoding='utf-8').splitlines()[0])
    assert live_frame['frame'] == 10 and live_frame['ms'] == 100 and live_frame['policy'] == 1
    assert (recorder.dir / live_frame['image']).read_bytes() == jpeg1
    assert live_frame['bars'][0]['level'] == 0.9 and live_frame['trials']['opportunity']['lead_ms'] == 180
    assert live_frame['player_window']['interfering'] is False

    player.sample({
        'available': True, 'truncated': False,
        'events': [
            {'source': 'player', 'control': 'w', 'at_ms': 130, 'down': True},
            {'source': 'player', 'control': 'w', 'at_ms': 160, 'down': False},
        ],
    }, stamp=170)
    episode.sample(11, 140, _make_bar_frame(0.9), 1)
    episode.sample(15, 180, _make_bar_frame(0.45), 1)
    episode.sample(16, 220, _make_bar_frame(0.45), 2)
    episode.sample(20, 450, _make_bar_frame(0.45), 2)

    final_stats = _bounded_call(lambda: episode.close_trace(reason='review_complete'))
    assert final_stats['status'] == 'closed' and final_stats['close_reason'] == 'review_complete'
    assert _bounded_call(lambda: episode.close_trace(reason='second')) == final_stats

    frame_rows = [json.loads(line) for line in frames_path.read_text(encoding='utf-8').splitlines()]
    assert [r['frame'] for r in frame_rows] == [10, 11, 15, 16, 20]
    assert frame_rows[1]['player_window']['interfering'] is True
    assert frame_rows[2]['frame_gap'] == 3
    assert frame_rows[3]['loss'] is not None and frame_rows[3]['loss']['amount'] > 0.3
    assert frame_rows[3]['player_window']['lagging'] is True
    assert frame_rows[4]['segment'] == 1

    edge_rows = [json.loads(line) for line in inputs_path.read_text(encoding='utf-8').splitlines()]
    assert [e['kind'] for e in edge_rows] == ['press', 'move_relative', 'press', 'release', 'release']
    assert edge_rows[1]['dx'] == 45 and edge_rows[1]['dy'] == -6 and edge_rows[1]['origin'] == 'pan'
    assert edge_rows[2]['prediction_frame'] == 10 and edge_rows[2]['trial']['move'] == 3
    assert edge_rows[3]['origin'] == 'reflex:timed_guard'
    assert edge_rows[4]['transferred'] is True and edge_rows[4]['origin'] == 'transferred'


def test_non_blocking_backpressure_drops_are_explicit_and_never_stall_producer(tmp_path, monkeypatch):
    gate = threading.Event()
    entered = threading.Event()
    recorder = EpisodeFrameTraceRecorder(tmp_path, label='bp', queue_size=3, meta_flush_interval_sec=0.05)
    orig_write = recorder._write_edge

    def slow_write_edge(item):
        entered.set()
        gate.wait(timeout=3.0)
        return orig_write(item)

    monkeypatch.setattr(recorder, '_write_edge', slow_write_edge)
    try:
        assert recorder.enqueue_edge(Edge(10, 1, 'w', True, 0, 0, None, False, 'keys')) is True
        assert entered.wait(timeout=2.0)
        started = perf_counter()
        results = [recorder.enqueue_edge(Edge(20 + i, 1, 'w', i % 2 == 0, 0, 0, None, False, 'keys')) for i in range(10)]
        assert (perf_counter() - started) * 1000 < 100.0
        assert results.count(True) == 3 and results.count(False) == 7
    finally:
        gate.set()

    _wait_until(lambda: not recorder._queue)
    assert recorder.enqueue_edge(Edge(200, 1, 'w', False, 0, 0, None, False, 'keys')) is True
    stats = _bounded_call(lambda: recorder.close(reason='normal'))
    assert stats['counts']['edges_received'] == 12
    assert stats['counts']['edges_written'] == 5
    assert stats['counts']['dropped_edges'] == 7
    rows = [json.loads(line) for line in (recorder.dir / 'inputs.jsonl').read_text(encoding='utf-8').splitlines()]
    assert rows[-1]['dropped_before'] == 7


def test_live_session_wiring_default_off_enabled_handoff_and_exception_cleanup(tmp_path, monkeypatch):
    from src.computer_use.fast_actor import live_session
    from src.computer_use.realtime import drive_vision

    app_id = 'b' * 64
    profile = tmp_path / 'profile' / 'anchor'
    profile.parent.mkdir(parents=True, exist_ok=True)
    archive = Archive(profile, app_id)
    run_root = archive.path.parent.parent / 'runs' / app_id

    from src.computer_use.realtime.action_space import TrackerConfig
    scope = NS(area=Box(x=0, y=0, width=160, height=90), controls=('w', 'move_relative'),
               threshold=0.8, tracker=TrackerConfig(backend='correlation'))
    view = NS(scope=scope, live_evidence=lambda *a: None)
    backend = NS(reflex_device=lambda w, o: NS(limit_pointer=lambda a: None, check=lambda: None))
    bindings = NS(updates=[], directions=lambda c: None, digest=lambda c: [], report=lambda *a: {'updates': []})

    monkeypatch.setattr(drive_vision, 'DriveDetector', lambda obs, sc: NS(panorama=NS(estimate=None)))
    monkeypatch.setattr(live_session.reflex, 'WgcStream', lambda w, o: NS(max_frame_age=0.2, stats=lambda: {}))

    def make_plan(trace_frames: bool):
        attempt = Attempt(LearningOptions(trace_frames=trace_frames), Strategy(), bindings, archive=archive)
        plan = LivePlan(view, None, 'goal', '', 1, [], None)
        plan.attempt = attempt
        return plan

    class StubEngine:
        def __init__(self, *, raise_exc: bool = False):
            self.raise_exc = raise_exc
            self.origin = 0.0
            self.token = NS(reason='review_complete', trigger=lambda r: None)
            self.errors, self.remaining_workers = [], []
            self.expired_evaluations = self.probe_skips = 0
            self.feedback = NS(stats=lambda: {'evaluated': 1, 'evaluated_fps': 30.0})
            self.scheduler = NS(held=False, stats=lambda: {'policies': 1})
            self.on_step = None

        def diagnostics(self):
            return {'preserved_parallel_field': True}

        def execute(self, *args, **kw):
            if self.on_step:
                self.on_step()
            if self.raise_exc:
                raise RuntimeError('boom during execute')
            return {'input_events': [{'source': 'agent'}]}

    # 1) Default OFF: no frame_traces dir, engine_diagnostics preserved.
    monkeypatch.setattr(live_session, 'ReflexEngine', lambda *a, **kw: StubEngine())
    plan_off = make_plan(trace_frames=False)
    res_off = plan_off.execute(backend, {}, {}, None, threading.Event())
    assert plan_off.attempt.episode.trace_recorder is None
    assert not (run_root / 'frame_traces').exists()
    assert res_off['reflex']['engine_diagnostics'] == {'preserved_parallel_field': True}
    assert 'frame_trace' not in res_off['reflex']['perception']

    # 2) Opt-in ON: writes under run_root/frame_traces, closes cleanly, surfaces in local_timing & handoff.
    plan_on = make_plan(trace_frames=True)
    eng_on = StubEngine()
    eng_on.on_step = lambda: (
        plan_on.attempt.episode.sample(1, 50, _make_bar_frame(0.8), 1),
        plan_on.attempt.episode.record(55, 1, 'w', True, 0, 0, None, origin='keys'),
    )
    monkeypatch.setattr(live_session, 'ReflexEngine', lambda *a, **kw: eng_on)
    res_on = plan_on.execute(backend, {}, {}, None, threading.Event())
    ft = res_on['reflex']['perception']['frame_trace']
    assert ft['status'] == 'closed' and ft['counts']['frames_written'] == 1 and ft['counts']['edges_written'] == 1
    assert Path(ft['dir']).parent == run_root / 'frame_traces'
    lt = local_timing(res_on['reflex'])
    assert lt['frame_trace']['dir'] == ft['dir']
    out = handoff({
        'status': 'completed', 'trace': [], 'assistance': {},
        'learning': {
            'loaded': {'application': app_id},
            'rounds': [{'round': 1, 'status': 'completed', 'local_timing': lt, 'bindings': {'updates': []}, 'selections': []}],
        },
    }, archive.path.parent.parent)
    assert out['learning']['rounds'][0]['frame_trace']['dir'] == ft['dir']

    # 3) Exception during execute: exception propagates, trace still closed & finalized.
    plan_err = make_plan(trace_frames=True)
    eng_err = StubEngine(raise_exc=True)
    eng_err.on_step = lambda: (
        plan_err.attempt.episode.sample(1, 60, _make_bar_frame(0.7), 1),
        plan_err.attempt.episode.record(65, 1, 'w', True, 0, 0, None, origin='keys'),
    )
    monkeypatch.setattr(live_session, 'ReflexEngine', lambda *a, **kw: eng_err)
    with pytest.raises(RuntimeError, match='boom during execute'):
        plan_err.execute(backend, {}, {}, None, threading.Event())
    rec_err = plan_err.attempt.episode.trace_recorder
    assert rec_err is not None and rec_err.stats()['status'] == 'closed' and rec_err.stats()['close_reason'] == 'exception'
    assert rec_err.enqueue_edge(Edge(99, 1, 'w', False, 0, 0, None, False, 'keys')) is False
    assert rec_err.stats()['counts']['dropped_after_close'] == 1

    # 4) No run_root -> explicit unavailable.
    attempt_no_root = Attempt(LearningOptions(trace_frames=True), Strategy(), bindings, archive=None)
    attempt_no_root.bind(scope)
    assert attach_episode_trace(attempt_no_root, scope) is None
    assert attempt_no_root.episode.stats()['frame_trace'] == {'enabled': True, 'status': 'unavailable', 'reason': 'no_run_root'}


def test_episode_observe_traces_normal_and_stale_epoch_frames_without_losing_samples(tmp_path):
    episode = Episode((160, 90), None, (), frozenset(), {'w', 'mouse_right'})
    recorder = EpisodeFrameTraceRecorder(tmp_path, label='obs', viewport=(160, 90))
    episode.attach_trace(recorder)
    stats = None
    try:
        cond, cancel, epoch1, epoch2 = threading.Condition(), threading.Event(), threading.Event(), threading.Event()
        player = PlayerTimeline({'w', 'mouse_right'})
        player.sample({'available': True, 'truncated': False, 'events': []}, stamp=500)
        writer = NS(
            control_epoch=epoch1, paused_at=None, partner=NS(timeline=player),
            generation=1, pending=None, drive=None,
            reactions=NS(meters=(), gauge_fired=False, release_armed=False), chunks=NS(cue_events=()), visual=NS(last_gauge_loss=0),
            record_trial_bars_evidence=lambda obs_ms: None,
            cue_events_at=lambda seq, *, through_ms, limit=None: (),
            cue_events_latest=lambda *, limit=None: (),
            trials_at=lambda seq, *, through_ms, first_frame=0: (),
        )
        frame_img = _make_bar_frame(0.8)
        engine = NS(
            condition=cond, cancel=cancel, origin=100.0,
            latest_frame=NS(seq=1, captured=100.10, pixels=frame_img),
            signal=NS(seq=1, match=NS(generation=1, gauge=None, resources=(), cue_diagnostics=())),
            scheduler=writer,
        )
        detector = NS(viewport=lambda px: px, prompt_viewport=lambda px: px)

        worker = threading.Thread(target=episode.observe, args=(engine, detector), daemon=True)
        worker.start()
        try:
            def _first_frame_published() -> bool:
                with cond:
                    return episode.latest is not None and episode.latest.sample.frame == 1

            _wait_until(_first_frame_published)
            with cond:
                epoch2.set()
                writer.control_epoch = epoch2
                engine.latest_frame = NS(seq=2, captured=100.20, pixels=frame_img)
                engine.signal = NS(seq=2, match=NS(generation=2, gauge=None, resources=(), cue_diagnostics=()))
                cond.notify_all()
            _wait_until(lambda: episode.stale >= 1)
        finally:
            with cond:
                cancel.set()
                cond.notify_all()
            worker.join(timeout=3.0)
            assert not worker.is_alive()

        stats = _bounded_call(lambda: episode.close_trace(reason='normal'))
    finally:
        if stats is None:
            _bounded_call(lambda: episode.close_trace(reason='exception'))

    assert stats['counts']['frames_written'] == 2 and stats['counts']['stale_epochs'] == 1
    rows = [json.loads(line) for line in (recorder.dir / 'frames.jsonl').read_text(encoding='utf-8').splitlines()]
    assert [(r['frame'], r['stale_epoch']) for r in rows] == [(1, False), (2, True)]
    assert rows[0]['player_window']['interfering'] is False


def test_windows_meta_atomic_replace_tolerates_transient_reader_and_reports_persistent_or_cleanup_failures(tmp_path, monkeypatch):
    from src.computer_use.fast_actor.learning.frame_trace_storage import write_json_atomic

    # 1) Exact real-world repro: reader holds meta.json open for ~18ms -> atomic replace waits briefly & succeeds!
    meta_path = tmp_path / 'meta.json'
    meta_path.write_text(json.dumps({'n': 1}), encoding='utf-8')
    reader = meta_path.open('rb')
    releaser = threading.Thread(target=lambda: (sleep(0.018), reader.close()), daemon=True)
    releaser.start()
    try:
        t0 = perf_counter()
        write_json_atomic(meta_path, {'n': 2}, replace_timeout_sec=0.15)
        elapsed = perf_counter() - t0
    finally:
        releaser.join(timeout=2.0)
        reader.close()
    assert elapsed < 0.25
    assert json.loads(meta_path.read_text(encoding='utf-8')) == {'n': 2}
    assert list(tmp_path.glob('meta.*.tmp')) == []

    # 2) Continuous concurrent observer reading meta.json while background writer flushes frames/edges -> zero errors, valid JSON!
    rec = EpisodeFrameTraceRecorder(tmp_path / 'conc', label='live', meta_flush_interval_sec=0.05)
    stop_reader = threading.Event()
    read_samples = [0]
    read_errors: list[BaseException] = []

    def observer():
        mpath = rec.dir / 'meta.json'
        while not stop_reader.is_set():
            try:
                with mpath.open('rb') as fp:
                    raw = fp.read()
                parsed = json.loads(raw.decode('utf-8'))
                assert parsed['owner'] == TRACE_OWNER
                read_samples[0] += 1
            except PermissionError:
                pass
            except BaseException as exc:  # pragma: no cover - surfaced below
                read_errors.append(exc)
                return
            sleep(0.002)

    obs_thread = threading.Thread(target=observer, daemon=True)
    obs_thread.start()
    try:
        motion = Motion(None, ())
        for i in range(1, 25):
            rec.enqueue_sample(SceneState(Sample(i, i * 20, 1, b'\xff\xd8\xff\xd9', 0.9, None, motion, 0), {}, (), None))
            rec.enqueue_edge(Edge(i * 20 + 5, 1, 'w', i % 2 == 1, 0, 0, None, False, 'keys'))
            sleep(0.01)
    finally:
        stop_reader.set()
        obs_thread.join(timeout=2.0)
    conc_stats = _bounded_call(rec.close)
    assert not read_errors and read_samples[0] >= 5
    assert conc_stats['status'] == 'closed' and conc_stats['counts']['write_errors'] == 0
    assert list(rec.dir.glob('meta.*.tmp')) == []

    # 3) Persistent WinError 5 beyond strict timeout -> fails boundedly, preserves original atomic content, cleans .tmp!
    locked_path = tmp_path / 'locked.json'
    locked_path.write_text(json.dumps({'n': 1}), encoding='utf-8')
    calls = [0]

    def always_denied(src, dst):
        calls[0] += 1
        raise PermissionError(13, 'Access is denied', str(src), 5, str(dst))

    monkeypatch.setattr(os, 'replace', always_denied)
    t0 = perf_counter()
    with pytest.raises(PermissionError) as exc_info:
        write_json_atomic(locked_path, {'n': 2}, replace_timeout_sec=0.04)
    elapsed = perf_counter() - t0
    assert exc_info.value.winerror == 5
    assert 0.03 <= elapsed < 0.25 and calls[0] >= 2
    assert json.loads(locked_path.read_text(encoding='utf-8')) == {'n': 1}  # Never degraded to non-atomic write!
    assert list(tmp_path.glob('locked.*.tmp')) == []

    # 4) Non-retryable OSError (e.g. disk full winerror=112) fails immediately on 1st attempt without retrying!
    disk_calls = [0]

    def disk_full(src, dst):
        disk_calls[0] += 1
        raise OSError(28, 'No space left', str(src), 112, str(dst))

    monkeypatch.setattr(os, 'replace', disk_full)
    with pytest.raises(OSError) as disk_exc:
        write_json_atomic(locked_path, {'n': 3}, replace_timeout_sec=0.2)
    assert disk_exc.value.winerror == 112 and disk_calls[0] == 1

    # 5) Temp cleanup failure after replace failure is explicitly reported (never silently swallowed) & marks recorder error!
    monkeypatch.setattr(os, 'replace', always_denied)
    orig_unlink = Path.unlink

    def fail_tmp_unlink(self, *args, **kwargs):
        if self.suffix == '.tmp':
            raise PermissionError(13, 'temp locked', str(self), 32)
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', fail_tmp_unlink)
    with pytest.raises(PermissionError) as clean_exc:
        write_json_atomic(locked_path, {'n': 4}, replace_timeout_sec=0.01)
    assert clean_exc.value.winerror == 5
    assert 'temp cleanup failed' in str(clean_exc.value) and 'temp locked' in str(clean_exc.value)
    # Verify recorder surfaces persistent meta failure explicitly as status='error' on close().
    monkeypatch.undo()
    err_rec = EpisodeFrameTraceRecorder(tmp_path / 'perm_fail', label='pf')
    monkeypatch.setattr(os, 'replace', always_denied)
    err_stats = _bounded_call(err_rec.close)
    assert err_stats['status'] == 'error' and err_stats['counts']['write_errors'] >= 1
    assert 'Access is denied' in (err_stats['last_error'] or '')
