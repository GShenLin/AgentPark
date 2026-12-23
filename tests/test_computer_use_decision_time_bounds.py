"""Offline cross-audit regressions: decision timestamps must never expand frame/edge last_ms or player_interference."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor import live_session
from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.policy import Box


def _blank_frame(seed: int) -> np.ndarray:
    img = np.zeros((90, 160, 3), dtype=np.uint8)
    img[:, :, 0] = (seed * 37) % 255
    img[10:30, 10:50, 1] = (seed * 73) % 255
    return img


def _encode_valid_jpeg(seed: int) -> tuple[bytes, str]:
    ok, buf = cv2.imencode('.jpg', _blank_frame(seed), [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    raw = buf.tobytes()
    return raw, base64.b64encode(raw).decode('ascii')


def _player_ev(key: str, at_ms: int, down: bool) -> dict:
    return {'control': key, 'at_ms': at_ms, 'down': down, 'source': 'player'}


def _player_timeline(events: list[dict], *, stamp: int) -> PlayerTimeline:
    tl = PlayerTimeline({'w'})
    tl.sample({'available': True, 'truncated': False, 'events': events}, stamp=stamp)
    return tl


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def _make_plan(episode: Episode, *, inference_ms: int = 240) -> LivePlan:
    scope = NS(area=Box(x=0, y=0, width=160, height=90), controls=('w',))
    plan = LivePlan(NS(scope=scope), None, 'goal', '', 10, [], None)
    plan.attempt = NS(episode=episode)
    plan.inference_ms = [inference_ms]
    return plan


def _deliver_axyb(ep: Episode) -> None:
    """Deliver frames a=100, b=160 and control edges x=184, y=185 in axyb order."""
    ep.sample(1, 100, _blank_frame(1), 1)
    ep.record(184, 1, 'w', True, 0, 0, None, origin='keys')
    ep.record(185, 1, 'w', False, 0, 0, None, origin='keys')
    ep.sample(2, 160, _blank_frame(2), 1)


def _trace_one_decision(
    plan: LivePlan,
    monkeypatch,
    *,
    origin: float,
    frame_seq: int,
    at_ms: int,
    decided_ms: int,
    b64_jpeg: str,
    decision: Decision,
    drive: Drive | None = None,
    policy: int | None = None,
    disposition: str = 'maintain',
) -> None:
    monkeypatch.setattr(live_session, 'perf_counter', lambda: origin + decided_ms / 1000.0)
    frame = NS(seq=frame_seq, captured=origin + at_ms / 1000.0)
    engine = NS(origin=origin)
    images = [('evidence', 'image/jpeg', b64_jpeg)]
    state = {'dispatched': ['w'], 'relative_counts': [0, 0], 'held': ['w'], 'stuck': False}
    plan._trace_decision(frame, engine, images, decision, drive, state, policy=policy, disposition=disposition)


def _assert_clean_counts(stats: dict, meta: dict) -> None:
    assert stats['status'] == 'closed' and meta['status'] == 'closed'
    for src in (stats['counts'], meta['counts']):
        assert src['write_errors'] == 0
        assert src['dropped_samples'] == 0
        assert src['dropped_edges'] == 0
        assert src['dropped_decisions'] == 0
        assert src['dropped_after_close'] == 0


def test_no_decision_control_baseline_axyb(tmp_path):
    """Control case without any decisions: last_ms=185, player_interference=100..185, interfering=False."""
    ep = Episode((160, 90), None, (), frozenset(), ['w'])
    rec = EpisodeFrameTraceRecorder(tmp_path / 'baseline', label='base', viewport=(160, 90))
    ep.attach_trace(rec)
    ep.player_trace = _player_timeline(
        [_player_ev('w', 300, True), _player_ev('w', 310, False)],
        stamp=500,
    )
    _deliver_axyb(ep)
    stats = ep.close_trace(reason='normal')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))

    _assert_clean_counts(stats, meta)
    assert stats['last_ms'] == 185 and meta['last_ms'] == 185
    assert stats['last_frame'] == 2 and meta['last_frame'] == 2
    assert stats['counts']['frames_written'] == 2 and stats['counts']['edges_written'] == 2
    assert stats['counts']['decisions_written'] == 0

    pi = meta['player_interference']
    assert pi['from_ms'] == 100 and pi['frame_ms'] == 185 and pi['through_ms'] == 185
    assert pi['incomplete'] is False and pi['interfering'] is False and pi['actions'] == []

    assert [r['ms'] for r in _read_jsonl(rec.dir / 'frames.jsonl')] == [100, 160]
    assert [r['ms'] for r in _read_jsonl(rec.dir / 'inputs.jsonl')] == [184, 185]
    assert _read_jsonl(rec.dir / 'decisions.jsonl') == []


@pytest.mark.parametrize('placement', ['after', 'before'])
def test_tail_decision_decided_ms_400_never_expands_last_ms_or_interference_or_lagging(tmp_path, monkeypatch, placement: str):
    """Exact cross-audit repro: maintain decision at at_ms=160, decided_ms=400 must keep 100..185 window."""
    origin = 1000.0
    raw_jpg, b64_jpg = _encode_valid_jpeg(11)
    decision = Decision(kind='maintain', summary='keep current stance')

    # Case A: stamp=500 with out-of-window player press 300..310 -> NOT flagged as interference!
    ep = Episode((160, 90), None, (), frozenset(), ['w'])
    rec = EpisodeFrameTraceRecorder(tmp_path / f'stamp500_{placement}', label='s500', viewport=(160, 90))
    ep.attach_trace(rec)
    ep.player_trace = _player_timeline(
        [_player_ev('w', 300, True), _player_ev('w', 310, False)],
        stamp=500,
    )
    plan = _make_plan(ep)

    if placement == 'before':
        _trace_one_decision(plan, monkeypatch, origin=origin, frame_seq=2, at_ms=160, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')
    _deliver_axyb(ep)
    if placement == 'after':
        _trace_one_decision(plan, monkeypatch, origin=origin, frame_seq=2, at_ms=160, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')

    stats = ep.close_trace(reason='normal')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    _assert_clean_counts(stats, meta)
    assert stats['last_ms'] == 185 and meta['last_ms'] == 185
    assert stats['last_frame'] == 2 and meta['last_frame'] == 2
    pi = meta['player_interference']
    assert pi['from_ms'] == 100 and pi['frame_ms'] == 185 and pi['through_ms'] == 185
    assert pi['incomplete'] is False and pi['interfering'] is False and pi['actions'] == []

    frames = _read_jsonl(rec.dir / 'frames.jsonl')
    edges = _read_jsonl(rec.dir / 'inputs.jsonl')
    decisions = _read_jsonl(rec.dir / 'decisions.jsonl')
    assert [r['ms'] for r in frames] == [100, 160]
    assert [r['ms'] for r in edges] == [184, 185]
    assert len(decisions) == 1
    drow = decisions[0]
    assert drow['frame'] == 2 and drow['at_ms'] == 160 and drow['decided_ms'] == 400
    assert drow['disposition'] == 'maintain' and drow['policy'] is None and drow['image_status'] == 'ok'
    assert (rec.dir / drow['image']).read_bytes() == raw_jpg

    # Case B: stamp=200 with NO player events -> must NOT become lagging/incomplete/interfering=True!
    ep2 = Episode((160, 90), None, (), frozenset(), ['w'])
    rec2 = EpisodeFrameTraceRecorder(tmp_path / f'stamp200_{placement}', label='s200', viewport=(160, 90))
    ep2.attach_trace(rec2)
    ep2.player_trace = _player_timeline([], stamp=200)
    plan2 = _make_plan(ep2)

    if placement == 'before':
        _trace_one_decision(plan2, monkeypatch, origin=origin, frame_seq=2, at_ms=160, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')
    _deliver_axyb(ep2)
    if placement == 'after':
        _trace_one_decision(plan2, monkeypatch, origin=origin, frame_seq=2, at_ms=160, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')

    stats2 = ep2.close_trace(reason='normal')
    meta2 = json.loads((rec2.dir / 'meta.json').read_text(encoding='utf-8'))
    _assert_clean_counts(stats2, meta2)
    assert stats2['last_ms'] == 185 and meta2['last_ms'] == 185
    assert stats2['last_frame'] == 2 and meta2['last_frame'] == 2
    pi2 = meta2['player_interference']
    assert pi2['from_ms'] == 100 and pi2['frame_ms'] == 185 and pi2['through_ms'] == 185
    assert pi2['incomplete'] is False and pi2['interfering'] is False and 'lagging' not in pi2 and pi2['actions'] == []
    drows2 = _read_jsonl(rec2.dir / 'decisions.jsonl')
    assert len(drows2) == 1 and drows2[0]['at_ms'] == 160 and drows2[0]['decided_ms'] == 400
    assert (rec2.dir / drows2[0]['image']).read_bytes() == raw_jpg


@pytest.mark.parametrize('placement', ['after', 'before'])
def test_head_and_tail_exceeding_decision_excludes_outside_player_events_and_keeps_in_window_ones(
    tmp_path, monkeypatch, placement: str,
):
    """Decision with at_ms=20 and decided_ms=400 never expands [100, 185] to [20, 400]; keeps real in-window inputs."""
    origin = 2000.0
    raw_jpg, b64_jpg = _encode_valid_jpeg(22)
    decision = Decision(kind='maintain', summary='early frame late decision')

    # 1) Outside-only player events at 42..44 and 300..310 -> interfering MUST stay False!
    ep_out = Episode((160, 90), None, (), frozenset(), ['w'])
    rec_out = EpisodeFrameTraceRecorder(tmp_path / f'outside_{placement}', label='out', viewport=(160, 90))
    ep_out.attach_trace(rec_out)
    ep_out.player_trace = _player_timeline(
        [
            _player_ev('w', 42, True), _player_ev('w', 44, False),
            _player_ev('w', 300, True), _player_ev('w', 310, False),
        ],
        stamp=500,
    )
    plan_out = _make_plan(ep_out)
    if placement == 'before':
        _trace_one_decision(plan_out, monkeypatch, origin=origin, frame_seq=9, at_ms=20, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')
    _deliver_axyb(ep_out)
    if placement == 'after':
        _trace_one_decision(plan_out, monkeypatch, origin=origin, frame_seq=9, at_ms=20, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')

    st_out = ep_out.close_trace(reason='normal')
    meta_out = json.loads((rec_out.dir / 'meta.json').read_text(encoding='utf-8'))
    _assert_clean_counts(st_out, meta_out)
    assert st_out['last_ms'] == 185 and meta_out['last_ms'] == 185
    assert st_out['last_frame'] == 2 and meta_out['last_frame'] == 2
    pi_out = meta_out['player_interference']
    assert pi_out['from_ms'] == 100 and pi_out['frame_ms'] == 185 and pi_out['through_ms'] == 185
    assert pi_out['incomplete'] is False and pi_out['interfering'] is False and pi_out['actions'] == []
    d_out = _read_jsonl(rec_out.dir / 'decisions.jsonl')
    assert len(d_out) == 1 and d_out[0]['frame'] == 9 and d_out[0]['at_ms'] == 20 and d_out[0]['decided_ms'] == 400
    assert (rec_out.dir / d_out[0]['image']).read_bytes() == raw_jpg
    assert meta_out['decisions']['retained_rows_range'] == {
        'first_index': 1, 'last_index': 1, 'first_frame': 9, 'last_frame': 9, 'first_at_ms': 20, 'last_at_ms': 20,
    }

    # 2) Mix of outside (42..44, 300..310) AND real in-window (120..130, 180..182) -> keeps ONLY 120..130 & 180..182!
    ep_in = Episode((160, 90), None, (), frozenset(), ['w'])
    rec_in = EpisodeFrameTraceRecorder(tmp_path / f'inside_{placement}', label='in', viewport=(160, 90))
    ep_in.attach_trace(rec_in)
    ep_in.player_trace = _player_timeline(
        [
            _player_ev('w', 42, True), _player_ev('w', 44, False),
            _player_ev('w', 120, True), _player_ev('w', 130, False),
            _player_ev('w', 180, True), _player_ev('w', 182, False),
            _player_ev('w', 300, True), _player_ev('w', 310, False),
        ],
        stamp=500,
    )
    plan_in = _make_plan(ep_in)
    if placement == 'before':
        _trace_one_decision(plan_in, monkeypatch, origin=origin, frame_seq=9, at_ms=20, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')
    _deliver_axyb(ep_in)
    if placement == 'after':
        _trace_one_decision(plan_in, monkeypatch, origin=origin, frame_seq=9, at_ms=20, decided_ms=400,
                            b64_jpeg=b64_jpg, decision=decision, disposition='maintain')

    st_in = ep_in.close_trace(reason='normal')
    meta_in = json.loads((rec_in.dir / 'meta.json').read_text(encoding='utf-8'))
    _assert_clean_counts(st_in, meta_in)
    assert st_in['last_ms'] == 185 and meta_in['last_ms'] == 185
    pi_in = meta_in['player_interference']
    assert pi_in['from_ms'] == 100 and pi_in['frame_ms'] == 185 and pi_in['through_ms'] == 185
    assert pi_in['incomplete'] is False and pi_in['interfering'] is True
    assert [(a['at_ms'], a['duration_ms'], a['control']) for a in pi_in['actions']] == [(120, 10, 'w'), (180, 2, 'w')]
    assert [r['ms'] for r in _read_jsonl(rec_in.dir / 'frames.jsonl')] == [100, 160]
    assert [r['ms'] for r in _read_jsonl(rec_in.dir / 'inputs.jsonl')] == [184, 185]
    d_in = _read_jsonl(rec_in.dir / 'decisions.jsonl')
    assert len(d_in) == 1 and d_in[0]['at_ms'] == 20 and d_in[0]['decided_ms'] == 400
    assert (rec_in.dir / d_in[0]['image']).read_bytes() == raw_jpg


def test_decisions_only_keeps_decision_evidence_and_leaves_top_bounds_empty_without_interference(tmp_path, monkeypatch):
    """With only decisions (no sampled frames or control edges), top last_ms/last_frame are None and no player_interference."""
    origin = 3000.0
    raw1, b64_1 = _encode_valid_jpeg(31)
    raw2, b64_2 = _encode_valid_jpeg(32)

    ep = Episode((160, 90), None, (), frozenset(), ['w'])
    rec = EpisodeFrameTraceRecorder(tmp_path / 'dec_only', label='donly', viewport=(160, 90))
    ep.attach_trace(rec)
    ep.player_trace = _player_timeline(
        [_player_ev('w', 42, True), _player_ev('w', 44, False), _player_ev('w', 300, True), _player_ev('w', 310, False)],
        stamp=500,
    )
    plan = _make_plan(ep)
    _trace_one_decision(
        plan, monkeypatch, origin=origin, frame_seq=7, at_ms=20, decided_ms=400,
        b64_jpeg=b64_1, decision=Decision(kind='maintain', summary='observe only'), disposition='maintain',
    )
    drive = Drive(view='pan', keys=['w'], travel=True)
    _trace_one_decision(
        plan, monkeypatch, origin=origin, frame_seq=15, at_ms=260, decided_ms=400,
        b64_jpeg=b64_2, decision=Decision(kind='drive', summary='advance', drive=drive),
        drive=drive, policy=1, disposition='queued_pending',
    )

    stats = ep.close_trace(reason='normal')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    _assert_clean_counts(stats, meta)

    # Top-level frame/edge bounds remain empty and no player_interference is synthesized.
    assert stats['last_ms'] is None and stats['last_frame'] is None
    assert meta['last_ms'] is None and meta['last_frame'] is None
    assert 'player_interference' not in meta
    assert _read_jsonl(rec.dir / 'frames.jsonl') == []
    assert _read_jsonl(rec.dir / 'inputs.jsonl') == []

    # Full decision evidence, both timestamps, real JPEGs, counts, and independent retention ranges are preserved.
    assert stats['counts']['decisions_written'] == 2 and stats['counts']['retained_decision_jpegs'] == 2
    drows = _read_jsonl(rec.dir / 'decisions.jsonl')
    assert len(drows) == 2
    assert [(r['frame'], r['at_ms'], r['decided_ms'], r['policy'], r['disposition']) for r in drows] == [
        (7, 20, 400, None, 'maintain'),
        (15, 260, 400, 1, 'queued_pending'),
    ]
    assert (rec.dir / drows[0]['image']).read_bytes() == raw1
    assert (rec.dir / drows[1]['image']).read_bytes() == raw2
    expected_range = {
        'first_index': 1, 'last_index': 2, 'first_frame': 7, 'last_frame': 15, 'first_at_ms': 20, 'last_at_ms': 260,
    }
    assert meta['decisions']['retained_rows_range'] == expected_range
    assert meta['decisions']['retained_images_range'] == expected_range
    assert stats['decisions']['retained_rows_range'] == expected_range
    assert stats['decisions']['retained_images_range'] == expected_range


def test_zero_ms_frame_with_late_decision_preserves_r173_bounds(tmp_path, monkeypatch):
    """Preserve R173 0ms lower bound when a late decision (decided_ms=400) is also traced."""
    origin = 4000.0
    raw_jpg, b64_jpg = _encode_valid_jpeg(41)
    ep = Episode((160, 90), None, (), frozenset(), ['w'])
    rec = EpisodeFrameTraceRecorder(tmp_path / 'zero_dec', label='zdec', viewport=(160, 90))
    ep.attach_trace(rec)
    ep.player_trace = _player_timeline(
        [_player_ev('w', 5, True), _player_ev('w', 15, False), _player_ev('w', 300, True), _player_ev('w', 310, False)],
        stamp=500,
    )
    plan = _make_plan(ep)
    ep.record(50, 1, 'w', True, 0, 0, None, origin='keys')
    ep.sample(1, 0, _blank_frame(1), 1)
    _trace_one_decision(
        plan, monkeypatch, origin=origin, frame_seq=1, at_ms=0, decided_ms=400,
        b64_jpeg=b64_jpg, decision=Decision(kind='maintain', summary='hold at 0ms'), disposition='maintain',
    )

    stats = ep.close_trace(reason='normal')
    meta = json.loads((rec.dir / 'meta.json').read_text(encoding='utf-8'))
    _assert_clean_counts(stats, meta)
    assert stats['last_ms'] == 50 and meta['last_ms'] == 50 and meta['last_frame'] == 1
    pi = meta['player_interference']
    assert pi['from_ms'] == 0 and pi['frame_ms'] == 50 and pi['through_ms'] == 50 and pi['interfering'] is True
    assert [(a['at_ms'], a['duration_ms']) for a in pi['actions']] == [(5, 10)]
    drows = _read_jsonl(rec.dir / 'decisions.jsonl')
    assert len(drows) == 1 and drows[0]['at_ms'] == 0 and drows[0]['decided_ms'] == 400
    assert (rec.dir / drows[0]['image']).read_bytes() == raw_jpg
