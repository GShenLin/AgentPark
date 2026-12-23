"""Contracts, snapshots, and pure row formatters for Episode frame/input diagnostics."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .attribution import shared_window
from .frame_trace_trials import (
    EdgeTrialSnapshot,
    extract_edge_trial,
    format_edge_trial,
    freeze_trial_pointers,
    snapshot_trial_pointers,
    thaw_trial_pointers,
)

TRACE_OWNER = 'agentpark.computer_use.frame_trace'
SCHEMA_VERSION = 1


EDGE_EPISODE_STATES = frozenset({'none', 'current', 'stale_epoch', 'unknown'})


@dataclass(frozen=True, slots=True)
class EdgeTraceItem:
    ms: int
    policy: int
    key: str
    down: bool
    dx: int
    dy: int
    prediction_frame: int | None
    transferred: bool
    origin: str | None
    trial: EdgeTrialSnapshot | None
    dropped_before: int
    order_seq: int | None = None
    episode_frame: int | None = None
    episode_publish_seq: int | None = None
    episode_state: str = 'unknown'


SubjectSummary = tuple[int, float, float, int, float, float, float, str]


@dataclass(frozen=True, slots=True)
class ForecastTraceSnapshot:
    move: int | None
    impact_key: str | None
    frame: int
    ms: int
    contact_ms: int
    correction_ms: int
    score: float
    tempo: float
    validated: bool
    source: str
    subject: int | None
    peak_frame: int | None
    aligned_subject: int | None
    motion_support: float | None
    region: tuple[int, int, int, int] | None


@dataclass(frozen=True, slots=True)
class SampleTraceItem:
    frame: int
    ms: int
    policy: int
    segment: int
    jpeg: bytes | None
    level: float | None
    obscured: bool
    bars: tuple[dict[str, Any], ...]
    loss: dict[str, Any] | None
    predictions: tuple[dict[str, Any], ...]
    forecast: ForecastTraceSnapshot | None
    subjects: tuple[SubjectSummary, ...]
    trials: Mapping[str, Any] | None
    player_window: dict[str, Any] | None
    unavailable: tuple[str, ...]
    stale_epoch: bool
    dropped_before: int
    ready_ms: int | None = None
    published_ms: int | None = None
    publish_seq: int | None = None


def unavailable_trace_stats(reason: str) -> dict[str, Any]:
    return {'enabled': True, 'status': 'unavailable', 'reason': reason}


def initial_trace_counts() -> dict[str, Any]:
    return {
        'samples_received': 0, 'frames_written': 0, 'jpegs_written': 0,
        'retained_jpegs': 0, 'retained_jpeg_bytes': 0,
        'evicted_jpegs': 0, 'evicted_jpeg_bytes': 0,
        'evicted_frame_segments': 0, 'evicted_edge_segments': 0,
        'edges_received': 0, 'edges_written': 0,
        'decisions_received': 0, 'decisions_written': 0, 'decision_jpegs_written': 0,
        'retained_decision_jpegs': 0, 'retained_decision_jpeg_bytes': 0,
        'evicted_decision_jpegs': 0, 'evicted_decision_jpeg_bytes': 0,
        'evicted_decision_segments': 0,
        'dropped_samples': 0, 'dropped_edges': 0, 'dropped_decisions': 0, 'dropped_after_close': 0,
        'dropped_decisions_writer_exited': 0, 'aborted_decisions_on_timeout': 0,
        'aborted_decisions_on_error': 0, 'blocked_decisions_locked_segments': 0,
        'capped_jpegs': 0, 'missing_jpegs': 0,
        'capped_decision_jpegs': 0, 'missing_decision_jpegs': 0, 'decode_error_decision_jpegs': 0,
        'frame_gaps': 0, 'discontinuities': 0, 'stale_epochs': 0,
        'inputs_truncated': False, 'prune_errors': 0, 'write_errors': 0,
    }


def is_combat_priority(item: SampleTraceItem) -> bool:
    """Prefer retaining combat/damage/prediction/trial frames over routine traversal during eviction."""
    if item.loss is not None or item.predictions or item.forecast is not None or item.stale_epoch:
        return True
    if not item.trials:
        return False
    if item.trials.get('opportunity') or item.trials.get('appointment') or item.trials.get('pending'):
        return True
    latest = item.trials.get('latest_trial')
    return bool(latest and (latest.get('state') == 'active' or latest.get('frame') == item.frame))


def build_player_window(player_trace, start_ms: int, end_ms: int) -> tuple[dict[str, Any] | None, int]:
    """Snapshot player interference for [start_ms, end_ms] from PlayerTimeline without disk I/O."""
    if player_trace is None:
        return None, -1
    window, through = player_trace.read(start_ms, end_ms, limit=32)
    if window is not None:
        result: dict[str, Any] = {
            'from_ms': window['from_ms'], 'through_ms': window['through_ms'], 'frame_ms': window['frame_ms'],
            'incomplete': bool(window['incomplete']), 'omitted': int(window['omitted']),
            'interfering': bool(shared_window(window, start_ms, end_ms)), 'actions': list(window['actions']),
        }
        if 'pointer_motion_ms' in window:
            result['pointer_motion_ms'] = list(window['pointer_motion_ms'])
        if 'transferred_to_player_ms' in window:
            result['transferred_to_player_ms'] = [list(x) for x in window['transferred_to_player_ms']]
        return result, through
    if through < end_ms:
        return {
            'from_ms': start_ms, 'through_ms': through, 'frame_ms': end_ms,
            'incomplete': True, 'lagging': True, 'omitted': 0, 'interfering': True, 'actions': [],
        }, through
    return {
        'from_ms': start_ms, 'through_ms': through, 'frame_ms': end_ms,
        'incomplete': False, 'omitted': 0, 'interfering': False, 'actions': [],
    }, through


def next_player_window(player_trace, prev_ms: int | None, last_through: int, end_ms: int) -> tuple[dict[str, Any] | None, int]:
    if prev_ms is None:
        start_ms = 0
    elif 0 <= last_through < prev_ms:
        start_ms = min(prev_ms, last_through + 1)
    else:
        start_ms = prev_ms
    return build_player_window(player_trace, start_ms, end_ms)


def _snapshot_subject(subject) -> SubjectSummary:
    number, x, y, age_ms, speed, acceleration, expansion, phase = subject.summary()
    return (
        int(number),
        float(x),
        float(y),
        int(age_ms),
        float(speed),
        float(acceleration),
        float(expansion),
        str(phase),
    )


def _snapshot_forecast(forecast) -> ForecastTraceSnapshot | None:
    if forecast is None:
        return None
    region: tuple[int, int, int, int] | None = None
    if forecast.region is not None:
        left, top, right, bottom = forecast.region
        region = (int(left), int(top), int(right), int(bottom))
    return ForecastTraceSnapshot(
        move=int(forecast.move) if forecast.move is not None else None,
        impact_key=str(forecast.impact_key) if forecast.impact_key is not None else None,
        frame=int(forecast.frame),
        ms=int(forecast.ms),
        contact_ms=int(forecast.contact_ms),
        correction_ms=int(forecast.correction_ms),
        score=round(float(forecast.score), 4),
        tempo=round(float(forecast.tempo), 4),
        validated=bool(forecast.validated),
        source=str(forecast.source),
        subject=int(forecast.subject) if forecast.subject is not None else None,
        peak_frame=int(forecast.peak_frame) if forecast.peak_frame is not None else None,
        aligned_subject=int(forecast.aligned_subject) if forecast.aligned_subject is not None else None,
        motion_support=round(float(forecast.motion_support), 4) if forecast.motion_support is not None else None,
        region=region,
    )


def _format_forecast(forecast: ForecastTraceSnapshot | None) -> dict[str, Any] | None:
    if forecast is None:
        return None
    return {
        'move': forecast.move,
        'impact_key': forecast.impact_key,
        'frame': forecast.frame,
        'ms': forecast.ms,
        'contact_ms': forecast.contact_ms,
        'correction_ms': forecast.correction_ms,
        'score': forecast.score,
        'tempo': forecast.tempo,
        'validated': forecast.validated,
        'source': forecast.source,
        'subject': forecast.subject,
        'peak_frame': forecast.peak_frame,
        'aligned_subject': forecast.aligned_subject,
        'motion_support': forecast.motion_support,
        'region': list(forecast.region) if forecast.region is not None else None,
    }


def sample_item_fields(state, *, trials: Mapping[str, Any] | None = None,
                       player_window: dict[str, Any] | None = None, stale_epoch: bool = False,
                       ready_ms: int | None = None, published_ms: int | None = None,
                       publish_seq: int | None = None) -> dict[str, Any]:
    s = state.sample
    bars = tuple(
        {'index': r.index, 'region': list(r.region), 'level': r.level, 'state': r.state, 'unavailable': list(r.unavailable)}
        for r in (s.resources or ())
    )
    preds = tuple(
        {'rule': p.rule, 'frame': p.frame, 'at_ms': p.at_ms, 'score': p.score, 'center': list(p.center) if p.center else None}
        for p in (state.predictions or ())
    )
    loss = ({
        'frame': s.loss.frame, 'at_ms': s.loss.at_ms, 'confirmed_ms': s.loss.confirmed_ms,
        'before': s.loss.before, 'after': s.loss.after, 'amount': s.loss.amount, 'decline_from': s.loss.decline_from,
    } if s.loss is not None else None)
    forecast = _snapshot_forecast(state.forecast)
    subjects = tuple(_snapshot_subject(subject) for subject in (s.subjects or ()))
    stale = bool(stale_epoch)
    return dict(
        frame=s.frame, ms=s.ms, policy=s.policy, segment=s.segment, jpeg=s.jpeg,
        level=s.level, obscured=bool(s.obscured), bars=bars, loss=loss, predictions=preds,
        forecast=forecast, subjects=subjects, trials=freeze_trial_pointers(trials), player_window=player_window,
        unavailable=tuple(sorted(state.unavailable)) if state.unavailable else (), stale_epoch=stale,
        ready_ms=int(ready_ms) if ready_ms is not None else None,
        published_ms=None if (stale or published_ms is None) else int(published_ms),
        publish_seq=None if (stale or publish_seq is None) else int(publish_seq),
    )


def edge_item_fields(edge, *, trial: EdgeTrialSnapshot | None = None,
                     order_seq: int | None = None, episode_frame: int | None = None,
                     episode_publish_seq: int | None = None, episode_state: str = 'unknown') -> dict[str, Any]:
    state = episode_state if episode_state in EDGE_EPISODE_STATES else 'unknown'
    has_episode = state in ('current', 'stale_epoch') and episode_frame is not None
    if state in ('current', 'stale_epoch') and episode_frame is None:
        state = 'none'
    return dict(
        ms=edge.ms, policy=edge.policy, key=edge.key, down=bool(edge.down),
        dx=int(edge.dx), dy=int(edge.dy), prediction_frame=edge.prediction_frame,
        transferred=bool(edge.transferred), origin=edge.origin, trial=trial,
        order_seq=int(order_seq) if order_seq is not None else None,
        episode_frame=int(episode_frame) if has_episode else None,
        episode_publish_seq=(
            int(episode_publish_seq) if (has_episode and episode_publish_seq is not None) else None
        ),
        episode_state=state,
    )


def format_frame_row(item: SampleTraceItem, *, index: int, frame_gap: int, dt_ms: int | None,
                     image_rel: str | None, image_bytes: int, image_status: str,
                     priority: bool, image_error: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        'type': 'frame', 'index': index, 'frame': item.frame, 'ms': item.ms,
        'ready_ms': item.ready_ms, 'published_ms': item.published_ms, 'publish_seq': item.publish_seq,
        'policy': item.policy, 'segment': item.segment, 'frame_gap': frame_gap, 'dt_ms': dt_ms,
        'stale_epoch': item.stale_epoch, 'priority': priority,
        'image': image_rel, 'image_bytes': image_bytes, 'image_status': image_status,
        'resource': {'level': item.level, 'obscured': item.obscured}, 'bars': list(item.bars),
        'loss': item.loss, 'predictions': list(item.predictions), 'forecast': _format_forecast(item.forecast),
        'subjects': [list(subject) for subject in item.subjects],
        'trials': thaw_trial_pointers(item.trials), 'player_window': item.player_window,
        'unavailable': list(item.unavailable), 'dropped_before': item.dropped_before,
    }
    if image_error is not None:
        row['image_error'] = image_error
    return row


def build_meta_payload(
    *, session_id: str, pid: int, status: str, writer_active: bool, label: str, application: str,
    started_at: str, finished_at: str | None, close_reason: str | None,
    viewport: list[int] | None, max_trace_dirs: int, max_frames: int,
    max_bytes: int, max_edges: int, max_segments: int, queue_size: int,
    frames_segments: list[str], inputs_segments: list[str], counts: dict[str, Any],
    last_frame: int | None, last_ms: int | None, last_error: str | None,
    prune_errors: list[str], player_interference: dict[str, Any] | None,
    max_decisions: int | None = None, max_decision_bytes: int | None = None,
    decision_queue_size: int | None = None, decisions_segments: list[str] | None = None,
    decisions_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    limits: dict[str, Any] = {
        'max_frames': max_frames, 'max_bytes': max_bytes, 'max_edges': max_edges,
        'max_segments': max_segments, 'queue_size': queue_size, 'retention_policy': 'rolling_combat_priority',
    }
    if max_decisions is not None:
        limits['max_decisions'] = max_decisions
    if max_decision_bytes is not None:
        limits['max_decision_bytes'] = max_decision_bytes
    if decision_queue_size is not None:
        limits['decision_queue_size'] = decision_queue_size
    files: dict[str, Any] = {
        'frames': frames_segments[-1] if frames_segments else None, 'frames_segments': frames_segments,
        'inputs': inputs_segments[-1] if inputs_segments else None, 'inputs_segments': inputs_segments,
        'images_dir': 'images',
    }
    if decisions_segments is not None:
        files['decisions'] = decisions_segments[-1] if decisions_segments else None
        files['decisions_segments'] = decisions_segments
        files['decision_images_dir'] = 'decision_images'
    payload: dict[str, Any] = {
        'owner': TRACE_OWNER, 'schema_version': SCHEMA_VERSION, 'session_id': session_id,
        'pid': pid, 'status': status, 'writer_active': writer_active, 'label': label, 'application': application,
        'started_at': started_at, 'finished_at': finished_at, 'close_reason': close_reason,
        'viewport': viewport, 'clock_source': 'qpc_ms_from_engine_origin',
        'privacy': {'scope': 'viewport_only_authorized_controls', 'local_only': True, 'retention_max_dirs': max_trace_dirs},
        'limits': limits,
        'files': files,
        'counts': counts, 'last_frame': last_frame, 'last_ms': last_ms, 'last_error': last_error,
    }
    if decisions_summary is not None:
        payload['decisions'] = decisions_summary
    if prune_errors:
        payload['prune_errors'] = prune_errors
    if player_interference is not None:
        payload['player_interference'] = player_interference
    return payload


def format_edge_row(item: EdgeTraceItem, *, index: int) -> dict[str, Any]:
    trial_payload = format_edge_trial(item.trial)
    kind = 'move_relative' if item.key == 'move_relative' else ('press' if item.down else 'release')
    return {
        'type': 'edge', 'index': index, 'ms': item.ms, 'order_seq': item.order_seq,
        'policy': item.policy, 'kind': kind,
        'key': item.key, 'down': item.down, 'dx': item.dx, 'dy': item.dy,
        'origin': item.origin, 'transferred': item.transferred,
        'prediction_frame': item.prediction_frame,
        'episode_frame': item.episode_frame,
        'episode_publish_seq': item.episode_publish_seq,
        'episode_state': item.episode_state,
        'trial': trial_payload, 'dropped_before': item.dropped_before,
    }
