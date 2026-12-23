"""Pure contracts, immutable action snapshots, JPEG decoding, and row formatters for decision tracing."""
from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

DEFAULT_MAX_DECISIONS = 512
DEFAULT_MAX_DECISION_BYTES = 64 * 1024 * 1024
DEFAULT_DECISION_QUEUE_SIZE = 64
MAX_SNAPSHOT_CHUNK_STEPS = 16
MAX_SNAPSHOT_TURNS = 16
DECISION_DISPOSITIONS = frozenset({'queued_pending', 'maintain', 'terminal', 'budget_exhausted', 'unknown'})


@dataclass(frozen=True, slots=True)
class DecisionTraceItem:
    frame: int
    at_ms: int
    decided_ms: int | None
    policy: int | None
    disposition: str
    b64_jpeg: str | None
    jpeg_bytes: bytes | None
    viewport: tuple[int, int] | None
    kind: str
    summary: str
    inference_ms: int | None
    drive: Any
    prev_dispatched: Any
    prev_relative_counts: Any
    held: Any
    stuck: Any
    counts_per_half: Any
    counts_per_90deg: Any
    counts_per_revolution: Any
    stillness_stops: Any
    dropped_before: int


@dataclass(frozen=True, slots=True)
class DecisionWriteResult:
    row_written: bool
    image_status: str
    evicted_jpegs: int
    evicted_jpeg_bytes: int
    evicted_segments: int
    retained_jpegs: int
    retained_jpeg_bytes: int
    segments: list[str]
    segments_changed: bool
    blocked_locked: bool
    errors: tuple[str, ...]
    prune_errors: tuple[str, ...]


def _freeze_value(value: Any) -> Any:
    """Deep-freeze nested containers so post-enqueue mutation cannot taint queued items."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    return str(value)


def _thaw_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, MappingProxyType):
        return {k: _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(v) for v in value]
    return value


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _snapshot_chunk(chunk: Any) -> dict[str, Any] | None:
    if chunk is None:
        return None
    raw_steps = list(_get_field(chunk, 'steps', ()) or ())
    steps: list[dict[str, Any]] = []
    for step in raw_steps[:MAX_SNAPSHOT_CHUNK_STEPS]:
        every = _get_field(step, 'every_ms', None)
        steps.append({
            'control': str(_get_field(step, 'control', '')),
            'at_ms': int(_get_field(step, 'at_ms', 0)),
            'duration_ms': int(_get_field(step, 'duration_ms', 90)),
            'count': int(_get_field(step, 'count', 1)),
            'every_ms': int(every) if every is not None else None,
        })
    out: dict[str, Any] = {
        'steps': steps,
        'repeat': bool(_get_field(chunk, 'repeat', False)),
        'repeat_from_ms': int(_get_field(chunk, 'repeat_from_ms', 0)),
        'interval_ms': int(_get_field(chunk, 'interval_ms', 0)),
        'preempt_movement': bool(_get_field(chunk, 'preempt_movement', False)),
    }
    if len(raw_steps) > MAX_SNAPSHOT_CHUNK_STEPS:
        out['omitted_steps'] = len(raw_steps) - MAX_SNAPSHOT_CHUNK_STEPS
    return out


def _snapshot_turns(turns: Any) -> tuple[list[dict[str, Any]], int]:
    raw_turns = list(turns or ())
    items = [
        {
            'at_ms': int(_get_field(t, 'at_ms', 0)),
            'yaw': int(_get_field(t, 'yaw', 0)),
            'pitch': int(_get_field(t, 'pitch', 0)),
            'pan_ms': int(_get_field(t, 'pan_ms', 450)),
        }
        for t in raw_turns[:MAX_SNAPSHOT_TURNS]
    ]
    return items, max(0, len(raw_turns) - MAX_SNAPSHOT_TURNS)


def snapshot_drive_info(raw_drive: Any) -> dict[str, Any] | None:
    """Capture a bounded, plain-data snapshot of resolved Drive actions & timing without object refs."""
    if raw_drive is None:
        return None
    keys = _get_field(raw_drive, 'keys', ())
    cues = _get_field(raw_drive, 'cues', ())
    chunk_snap = _snapshot_chunk(_get_field(raw_drive, 'chunk', None))
    stillness_snap = _snapshot_chunk(_get_field(raw_drive, 'on_stillness', None))
    button = _get_field(raw_drive, 'button', None)
    hold_ms = _get_field(raw_drive, 'hold_ms', None)
    interval_ms = _get_field(raw_drive, 'interval_ms', None)
    turns, omitted_turns = _snapshot_turns(_get_field(raw_drive, 'turns', ()))
    chunk_wait = _get_field(raw_drive, 'chunk_wait_ms', None)
    chunk_prompt_raw = _get_field(raw_drive, 'chunk_prompt', None)
    chunk_prompt = None
    if chunk_prompt_raw is not None:
        p_region = _get_field(chunk_prompt_raw, 'region', None)
        chunk_prompt = {
            'control': str(_get_field(chunk_prompt_raw, 'control', '')),
            'region': (
                {
                    'x': int(_get_field(p_region, 'x', 0)),
                    'y': int(_get_field(p_region, 'y', 0)),
                    'width': int(_get_field(p_region, 'width', 0)),
                    'height': int(_get_field(p_region, 'height', 0)),
                }
                if p_region is not None else None
            ),
        }
    review_ms = _get_field(raw_drive, 'review_ms', None)
    aim_x = _get_field(raw_drive, 'aim_x', None)
    turn_deg = _get_field(raw_drive, 'turn_deg', None)
    keys_ms = _get_field(raw_drive, 'keys_ms', None)
    out: dict[str, Any] = {
        'view': str(_get_field(raw_drive, 'view', '')) if _get_field(raw_drive, 'view', None) is not None else None,
        'keys': [str(k) for k in (keys or ())],
        'travel': bool(_get_field(raw_drive, 'travel', False)),
        'aim_x': int(aim_x) if aim_x is not None else None,
        'turn_deg': int(turn_deg) if turn_deg is not None else None,
        'yaw': int(_get_field(raw_drive, 'yaw', 0) or 0),
        'pitch': int(_get_field(raw_drive, 'pitch', 0) or 0),
        'pitch_enabled': bool(_get_field(raw_drive, 'pitch_enabled', False)),
        'pan_ms': int(_get_field(raw_drive, 'pan_ms', 450) or 0),
        'turns': turns,
        'stillness_yaw': int(_get_field(raw_drive, 'stillness_yaw', 0) or 0),
        'stillness_resume': bool(_get_field(raw_drive, 'stillness_resume', False)),
        'on_stillness': stillness_snap,
        'keys_ms': int(keys_ms) if keys_ms is not None else None,
        'review_ms': int(review_ms) if review_ms is not None else None,
        'button': str(button) if button is not None else None,
        'hold_ms': int(hold_ms) if (button is not None and hold_ms is not None) else None,
        'interval_ms': int(interval_ms) if (button is not None and interval_ms is not None) else None,
        'has_chunk': bool(_get_field(raw_drive, 'has_chunk', chunk_snap is not None)),
        'chunk': chunk_snap,
        'chunk_wait_ms': int(chunk_wait) if chunk_wait is not None else None,
        'chunk_requires_unchanged': bool(_get_field(raw_drive, 'chunk_requires_unchanged', False)),
        'chunk_prompt': chunk_prompt,
        'cues': int(cues) if isinstance(cues, int) else len(cues or ()),
    }
    if omitted_turns:
        out['omitted_turns'] = omitted_turns
    return out


def decision_item_fields(
    *, frame_seq: int, at_ms: int, decision_kind: str, summary: str,
    state: Mapping[str, Any] | None = None, b64_jpeg: str | None = None, jpeg_bytes: bytes | None = None,
    raw_drive: Any = None, inference_ms: int | None = None, viewport: tuple[int, int] | None = None,
    decided_ms: int | None = None, policy: int | None = None, disposition: str = 'unknown',
) -> dict[str, Any]:
    """Build a non-blocking, I/O-free, deeply frozen snapshot dict for enqueueing a decision item."""
    st = state if isinstance(state, Mapping) else {}
    drive_snap = snapshot_drive_info(raw_drive)
    return dict(
        frame=int(frame_seq), at_ms=int(at_ms),
        decided_ms=int(decided_ms) if decided_ms is not None else None,
        policy=int(policy) if policy is not None else None,
        disposition=disposition if disposition in DECISION_DISPOSITIONS else 'unknown',
        b64_jpeg=b64_jpeg, jpeg_bytes=bytes(jpeg_bytes) if jpeg_bytes is not None else None,
        viewport=(int(viewport[0]), int(viewport[1])) if viewport is not None else None,
        kind=str(decision_kind), summary=str(summary),
        inference_ms=int(inference_ms) if inference_ms is not None else None,
        drive=_freeze_value(drive_snap) if drive_snap is not None else None,
        prev_dispatched=_freeze_value(st.get('dispatched')),
        prev_relative_counts=_freeze_value(st.get('relative_counts')),
        held=_freeze_value(st.get('held')), stuck=_freeze_value(st.get('stuck')),
        counts_per_half=_freeze_value(st.get('counts_per_half')),
        counts_per_90deg=_freeze_value(st.get('counts_per_90deg')),
        counts_per_revolution=_freeze_value(st.get('counts_per_revolution')),
        stillness_stops=_freeze_value(st.get('stillness_stops')),
    )


def decision_image_name(index: int, frame: int, at_ms: int) -> str:
    return f'd{max(1, int(index)):06d}_f{max(0, int(frame)):06d}_{max(0, int(at_ms)):08d}.jpg'


def decode_decision_jpeg(item: DecisionTraceItem) -> tuple[bytes | None, str | None, str | None]:
    """Decode JPEG bytes on the writer thread. Never silently swallows decode corruption."""
    if item.jpeg_bytes is not None:
        return (item.jpeg_bytes, None, None) if item.jpeg_bytes else (None, 'missing', None)
    if item.b64_jpeg is None or item.b64_jpeg == '':
        return None, 'missing', None
    if not isinstance(item.b64_jpeg, str):
        return None, 'decode_error', f'TypeError: expected base64 str, got {type(item.b64_jpeg).__name__}'
    try:
        raw = base64.b64decode(item.b64_jpeg, validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
        return None, 'decode_error', f'{type(exc).__name__}: {exc}'
    return (raw, None, None) if raw else (None, 'missing', None)


def format_decision_row(
    item: DecisionTraceItem, *, index: int, image_rel: str | None, image_bytes: int,
    image_status: str, image_error: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        'type': 'decision', 'index': index, 'frame': item.frame, 'at_ms': item.at_ms,
        'decided_ms': item.decided_ms, 'policy': item.policy, 'disposition': item.disposition,
        'image': image_rel, 'image_bytes': image_bytes, 'image_status': image_status,
        'viewport': list(item.viewport) if item.viewport else None,
        'kind': item.kind, 'summary': item.summary, 'inference_ms': item.inference_ms,
        'drive': _thaw_value(item.drive),
        'prev_dispatched': _thaw_value(item.prev_dispatched),
        'prev_relative_counts': _thaw_value(item.prev_relative_counts),
        'held': _thaw_value(item.held), 'stuck': _thaw_value(item.stuck),
        'counts_per_half': _thaw_value(item.counts_per_half),
        'counts_per_90deg': _thaw_value(item.counts_per_90deg),
        'counts_per_revolution': _thaw_value(item.counts_per_revolution),
        'stillness_stops': _thaw_value(item.stillness_stops),
        'dropped_before': item.dropped_before,
    }
    if image_error is not None:
        row['image_error'] = image_error
    return row


def overlay_decision_summary(
    base: dict[str, Any],
    counts: Mapping[str, Any],
    *,
    dropped_after_close: int,
    provisional_segments: list[str] | None = None,
) -> dict[str, Any]:
    """Return a copy of the writer-maintained summary overlaid with live queue/abort/rollover state."""
    out = dict(base)
    out['received'] = int(counts.get('decisions_received', 0))
    out['written'] = int(counts.get('decisions_written', 0))
    out['retained_images'] = int(counts.get('retained_decision_jpegs', 0))
    out['retained_image_bytes'] = int(counts.get('retained_decision_jpeg_bytes', 0))
    if provisional_segments is not None:
        allowed = set(provisional_segments)
        segs = [dict(s) for s in out['segments'] if s['file'] in allowed]
        out['segments'] = segs
        out['retained_rows'] = sum(s['rows'] for s in segs)
        out['retained_rows_range'] = (
            {
                'first_index': segs[0]['first_index'], 'last_index': segs[-1]['last_index'],
                'first_frame': segs[0]['first_frame'], 'last_frame': segs[-1]['last_frame'],
                'first_at_ms': segs[0]['first_at_ms'], 'last_at_ms': segs[-1]['last_at_ms'],
            }
            if segs else None
        )
    reasons = dict(out['missing_reasons'])
    reasons['dropped_backpressure'] = int(counts.get('dropped_decisions', 0))
    reasons['dropped_writer_exited'] = int(counts.get('dropped_decisions_writer_exited', 0))
    reasons['aborted_on_timeout'] = int(counts.get('aborted_decisions_on_timeout', 0))
    reasons['aborted_on_writer_error'] = int(counts.get('aborted_decisions_on_error', 0))
    reasons['dropped_after_close'] = int(dropped_after_close)
    out['missing_reasons'] = reasons
    return out
