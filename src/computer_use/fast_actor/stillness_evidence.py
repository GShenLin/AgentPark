"""Pure interval-aligned stillness and objective frame-change evidence helpers."""
from __future__ import annotations

import base64
import json

import cv2
import numpy as np

from .progress import Image

STILLNESS_HISTORY_WINDOW = 6
_INTERVAL_SUMMARY_LIMIT = 5
_DIFF_GRID = (96, 54)
_GRAY_DIFF_STEP = 8


def _pixels_to_small_gray(pixels: np.ndarray, view=None) -> np.ndarray:
    arr = pixels
    size = getattr(view, 'size', None)
    if (isinstance(size, tuple) and len(size) == 2
            and size[0] > 0 and size[1] > 0 and arr.shape[1::-1] != size):
        rect = getattr(view, 'rect', None)
        if rect is not None and arr.shape[1::-1] == (rect[2] - rect[0], rect[3] - rect[1]):
            arr = cv2.resize(arr, size, interpolation=cv2.INTER_LINEAR)
    scope = getattr(view, 'scope', None)
    area = getattr(scope, 'area', None)
    if area is not None and hasattr(area, 'crop'):
        h, w = arr.shape[:2]
        if area.x >= 0 and area.y >= 0 and area.x + area.width <= w and area.y + area.height <= h:
            arr = area.crop(arr)
    if arr.ndim == 2:
        gray = arr
    elif arr.ndim == 3 and arr.shape[2] == 4:
        gray = cv2.cvtColor(arr, cv2.COLOR_BGRA2GRAY)
    elif arr.ndim == 3 and arr.shape[2] == 3:
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    else:
        raise ValueError(f'Unsupported frame pixel shape for gray diff: {arr.shape}')
    return cv2.resize(gray, _DIFF_GRID, interpolation=cv2.INTER_AREA)


def sample_small_gray(frame, image: Image, view=None) -> np.ndarray | None:
    """Sample a 96x54 grayscale viewport thumbnail from raw pixels or a single encoded image."""
    pixels = getattr(frame, 'pixels', None)
    if isinstance(pixels, np.ndarray) and pixels.size > 0:
        return _pixels_to_small_gray(pixels, view=view)
    mime, data = image[1], image[2]
    if not mime or not isinstance(mime, str) or not mime.startswith('image/'):
        return None
    if not data or not isinstance(data, str):
        raise ValueError(f'Missing encoded image payload for {mime}.')
    raw = base64.b64decode(data, validate=True)
    if not raw:
        raise ValueError(f'Empty decoded image payload for {mime}.')
    buf = np.frombuffer(raw, dtype=np.uint8)
    gray = cv2.imdecode(buf, cv2.IMREAD_REDUCED_GRAYSCALE_4) if mime == 'image/jpeg' else None
    if gray is None:
        gray = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
    if gray is None or gray.size == 0:
        raise ValueError(f'Failed to decode {mime} image payload.')
    return cv2.resize(gray, _DIFF_GRID, interpolation=cv2.INTER_AREA)


def frame_diff_gt8(prev_gray: np.ndarray | None, curr_gray: np.ndarray | None) -> float | None:
    if prev_gray is None or curr_gray is None or prev_gray.shape != curr_gray.shape:
        return None
    delta = np.abs(curr_gray.astype(np.int16) - prev_gray.astype(np.int16))
    return round(float(np.mean(delta > _GRAY_DIFF_STEP)), 4)


def summarize_movement_ms(movement_ms) -> dict[str, int] | None:
    if not movement_ms:
        return None
    totals: dict[str, int] = {}
    for item in movement_ms:
        if len(item) >= 3:
            key, dur = str(item[0]), int(item[2])
            if dur > 0:
                totals[key] = totals.get(key, 0) + dur
    return totals or None


def interval_withheld(state: dict, prev_seq: int | None, frame_seq: int) -> bool:
    """True only if control withholding occurred during (prev_seq, frame_seq], never from stale history."""
    if state.get('withheld') or state.get('interval_blocked_controls'):
        return True
    for item in state.get('withheld_states') or ():
        if not isinstance(item, dict):
            continue
        ev_frame = item.get('frame')
        if ev_frame is None:
            return True
        if (prev_seq is None or int(ev_frame) > prev_seq) and int(ev_frame) <= frame_seq:
            return True
    return False


def stillness_key(event: dict) -> tuple[int | None, int]:
    return (event.get('policy'), int(event['frame']))


def _apply_after_capture_fields(record: dict, event: dict) -> None:
    for field in ('after_capture_presses', 'after_capture_continued', 'after_capture_yielded'):
        val = event.get(field)
        if val:
            record[field] = dict(val) if isinstance(val, dict) else list(val)
        else:
            record.pop(field, None)


def stillness_record(event: dict, *, interval: str, controls: list[str],
                     relative_counts: tuple[int, int] | list[int], state: dict,
                     diff_gt8: float | None, withheld_in_interval: bool) -> dict:
    keys = list(event['keys']) if event.get('keys') else [c for c in controls if c != 'move_relative']
    record = dict(
        interval=interval,
        frame=int(event['frame']),
        policy=event.get('policy'),
        keys=keys,
        held_ms=event.get('held_ms'),
        state=event.get('state'),
        dx=int(relative_counts[0]),
        dy=int(relative_counts[1]),
    )
    if not controls:
        record['no_reported_actor_input'] = True
    if event.get('control'):
        record['reflex'] = event['control']
    aligned = bool(event.get('reflex_edges_aligned'))
    if aligned:
        if event.get('interval_presses'):
            record['reflex_presses'] = dict(event['interval_presses'])
        if event.get('interval_continued'):
            record['reflex_continued'] = list(event['interval_continued'])
        interval_yielded = event.get('interval_yielded')
        if interval_yielded:
            record['yielded'] = dict(interval_yielded)
        _apply_after_capture_fields(record, event)
    else:
        if event.get('presses'):
            record['reflex_presses'] = dict(event['presses'])
        interval_yielded = event.get('yielded')
        if interval_yielded:
            record['yielded'] = dict(interval_yielded)
    if event.get('yaw'):
        record['stillness_yaw'] = event['yaw']
    if event.get('inspection'):
        record['inspection'] = True
    if event.get('sector_flow_px') is not None:
        record['sector_flow_px'] = list(event['sector_flow_px'])
    elif state.get('sector_flow_px') is not None:
        record['sector_flow_px'] = list(state['sector_flow_px'])
    feature_motion = state.get('feature_motion')
    if isinstance(feature_motion, dict) and feature_motion.get('median_px_per_sample') is not None:
        record['feature_motion_px'] = feature_motion['median_px_per_sample']
    if diff_gt8 is not None:
        record['frame_diff_gt8'] = diff_gt8
    if state.get('player_assisted') or state.get('player_actions') or interval_yielded:
        record['player_assisted'] = True
    if withheld_in_interval:
        record['withheld'] = True
    if state.get('interrupted_policy'):
        record['interrupted'] = state['interrupted_policy'].get('reason')
    return record


def extract_stillness_followup(event: dict) -> dict | None:
    if not event.get('reflex_edges_aligned'):
        return None
    presses = event.get('interval_presses') or {}
    continued = event.get('interval_continued') or []
    yielded = event.get('interval_yielded') or {}
    if not (presses or continued or yielded):
        return None
    followup = dict(from_frame=int(event['frame']), policy=event.get('policy'), state=event.get('state'))
    if presses:
        followup['presses'] = dict(presses)
    if continued:
        followup['continued'] = list(continued)
    if yielded:
        followup['yielded'] = dict(yielded)
    return followup


def update_stillness_record(record: dict, event: dict, *, aligned_record: bool = False) -> dict | None:
    """Update lifecycle status on the originating stillness record without backfilling later-interval edges."""
    if 'state' in event:
        record['state'] = event['state']
    if event.get('control'):
        record['reflex'] = event['control']
    if event.get('yaw'):
        record['stillness_yaw'] = event['yaw']
    if event.get('reflex_edges_aligned'):
        _apply_after_capture_fields(record, event)
        return extract_stillness_followup(event)
    if aligned_record:
        return None
    if event.get('presses'):
        record['reflex_presses'] = dict(event['presses'])
    if event.get('yielded'):
        record['yielded'] = dict(event['yielded'])
        record['player_assisted'] = True
    return None


def post_stillness_summary(row: dict) -> dict:
    status: list[str] = []
    followups = row.get('stillness_reflex') or []
    if row['active_stillness_reflex']:
        status.append('stillness_reflex_active')
    if any(f.get('presses') or f.get('continued') for f in followups):
        status.append('stillness_reflex_executed')
    if row['dx'] or row['dy'] or 'move_relative' in row['controls']:
        status.append('camera_turned')
    if row['player_assisted'] or any(f.get('yielded') for f in followups):
        status.append('player_assisted')
    if row['withheld']:
        status.append('withheld')
    if row['interrupted']:
        status.append(f"interrupted:{row['interrupted']}")
    if not row['controls']:
        status.append('no_reported_actor_input')
    elif not status:
        status.append('no_stillness')
    item = dict(
        interval=row['interval'],
        controls=row['controls'],
        dx=row['dx'],
        dy=row['dy'],
        status=status,
    )
    if followups:
        item['stillness_reflex'] = [dict(f) for f in followups]
    if row.get('move_ms'):
        item['move_ms'] = dict(row['move_ms'])
    if row['frame_diff_gt8'] is not None:
        item['frame_diff_gt8'] = row['frame_diff_gt8']
    if row['feature_motion_px'] is not None:
        item['feature_motion_px'] = row['feature_motion_px']
    return item


def interval_change_summary(row: dict) -> dict:
    item = dict(
        interval=row['interval'],
        controls=row['controls'],
        dx=row['dx'],
        dy=row['dy'],
    )
    if row.get('move_ms'):
        item['move_ms'] = dict(row['move_ms'])
    if row['frame_diff_gt8'] is not None:
        item['frame_diff_gt8'] = row['frame_diff_gt8']
    if row['feature_motion_px'] is not None:
        item['feature_motion_px'] = row['feature_motion_px']
    if row.get('stillness_reflex'):
        item['stillness_reflex'] = [dict(f) for f in row['stillness_reflex']]
    if row['player_assisted'] or any(f.get('yielded') for f in row.get('stillness_reflex') or ()):
        item['player_assisted'] = True
    if row['withheld']:
        item['withheld'] = True
    if row['interrupted']:
        item['interrupted'] = row['interrupted']
    return item


def _repeated_stops(intervals: list[dict]) -> str:
    """Describe successive stopped policies, not a guess at the obstacle or a forced turn."""
    keys = None
    policies = []
    changes = []
    for row in reversed(intervals):
        if not row['stillness'] or row['player_assisted'] or row['withheld'] or row['interrupted']:
            break
        # A stop, detour, and second stop under one policy count as one attempt.
        event = row['stillness'][-1]
        policy = event['policy']
        held = sorted(event['keys'])
        if (policy is None or not held or event.get('no_reported_actor_input') or event.get('yielded')
                or (policies and (policy != policies[-1] - 1 or held != keys))):
            break
        keys = held
        policies.append(policy)
        if row['frame_diff_gt8'] is None:
            break
        changes.append(row['frame_diff_gt8'])
    if len(policies) < 2:
        return ''
    return (
        f' Repeated stops with {keys} across {len(policies)} consecutive policies. '
        f'Fractions of viewport pixels changing by >8 between these reviews, oldest first: '
        f'{changes[:len(policies)-1][::-1]}. '
        'Check current landmarks, active detours and menus. If still pinned, change approach toward '
        'a visible opening instead of extending the same hold.'
    )


def format_observation_context(intervals: list[dict], current_frame: int, *, measuring: bool = False) -> str:
    recent_stillness = [ev for row in intervals for ev in row['stillness']]
    if recent_stillness:
        last_idx = max(i for i, row in enumerate(intervals) if row['stillness'])
        prior_followups = [
            dict(interval=row['interval'], **f)
            for row in intervals[:last_idx + 1]
            for f in (row.get('stillness_reflex') or ())
        ]
        post = [post_stillness_summary(row) for row in intervals[last_idx + 1:]]
        summary = (
            f' Recent stillness (historical; check Current frame {current_frame}, motion, turns, reflexes, '
            f'withheld/unreported inputs, and player actions): '
            f'{json.dumps(recent_stillness, separators=(",", ":"))}.'
        )
        if prior_followups:
            summary += (
                f' Stillness reflex actions in recent intervals: '
                f'{json.dumps(prior_followups, separators=(",", ":"))}.'
            )
        if post:
            summary += f' Intervals after latest stillness: {json.dumps(post, separators=(",", ":"))}.'
        return summary if measuring else summary + _repeated_stops(intervals)
    if measuring:
        return ''
    measured = [
        row for row in intervals
        if row['frame_diff_gt8'] is not None or row['feature_motion_px'] is not None
    ][-_INTERVAL_SUMMARY_LIMIT:]
    emit_measured = any(c != 'move_relative' for row in measured for c in row['controls'])
    carried_ids = {id(row) for row in measured} if emit_measured else set()
    uncarried_followups = [
        dict(interval=row['interval'], **f)
        for row in intervals
        if id(row) not in carried_ids
        for f in (row.get('stillness_reflex') or ())
    ]
    parts: list[str] = []
    if uncarried_followups:
        parts.append(
            f' Stillness reflex actions in recent intervals: '
            f'{json.dumps(uncarried_followups, separators=(",", ":"))}.'
        )
    if emit_measured:
        rows = [interval_change_summary(row) for row in measured]
        parts.append(
            f' Recent interval changes (historical viewport diff >8 and motion per interval, '
            f'not a pass/blocked verdict; empty controls only means none reported in that snapshot; '
            f'verify on Current frame {current_frame}): '
            f'{json.dumps(rows, separators=(",", ":"))}.'
        )
    return ''.join(parts)
