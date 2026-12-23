"""Bounded per-frame subject track summaries prioritizing displayed candidate matching subjects."""
from __future__ import annotations

from collections.abc import Sequence

from .recording_types import Sample

MAX_FRAME_SUBJECT_TRACKS = 4


def _is_int_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _nominated_subjects_by_frame(
    selected: Sequence[Sample],
    candidate_phases: Sequence[dict],
) -> dict[int, list[int]]:
    """Map displayed matching frames to distinct nominated subject IDs from displayed candidates."""
    by_frame = {s.frame: s for s in selected}
    nominated: dict[int, list[int]] = {}
    for phase in candidate_phases:
        if not isinstance(phase, dict):
            continue
        if phase.get('source') == 'appearance':
            continue
        confirm_frame = phase.get('frame')
        match_frame = phase.get('matching_frame')
        subject = phase.get('subject')
        if not (_is_int_id(confirm_frame) and _is_int_id(match_frame) and _is_int_id(subject)):
            continue
        confirm_sample = by_frame.get(confirm_frame)
        match_sample = by_frame.get(match_frame)
        if confirm_sample is None or match_sample is None:
            continue
        if match_sample.segment != confirm_sample.segment:
            continue
        bucket = nominated.setdefault(match_frame, [])
        if subject not in bucket:
            bucket.append(subject)
    return nominated


def _select_frame_subjects(
    subjects: Sequence,
    nominated_ids: Sequence[int],
    *,
    limit: int = MAX_FRAME_SUBJECT_TRACKS,
) -> list:
    """Keep up to `limit` real subjects on one frame, preserving order and swapping in nominated IDs."""
    if limit <= 0 or not subjects:
        return []
    if len(subjects) <= limit or not nominated_ids:
        return list(subjects[:limit])

    by_id: dict[int, object] = {}
    for subj in subjects:
        by_id.setdefault(subj.number, subj)

    active: list[int] = []
    seen_active: set[int] = set()
    for sid in nominated_ids:
        if sid in by_id and sid not in seen_active:
            seen_active.add(sid)
            active.append(sid)
            if len(active) >= limit:
                break
    if not active:
        return list(subjects[:limit])

    head = list(subjects[:limit])
    head_ids = {subj.number for subj in head}
    if not any(sid not in head_ids for sid in active):
        return head

    # A swap is required: stably deduplicate by local track ID (first occurrence wins)
    # so duplicate raw entries cannot consume protected slots or displace nominated IDs.
    dedup_head = list(by_id.values())[:limit]
    dedup_head_ids = {subj.number for subj in dedup_head}
    missing = [sid for sid in active if sid not in dedup_head_ids]
    if not missing:
        return dedup_head

    evict_indices: set[int] = set()
    need = len(missing)
    for idx in range(len(dedup_head) - 1, -1, -1):
        if need <= 0:
            break
        if dedup_head[idx].number not in seen_active:
            evict_indices.add(idx)
            need -= 1

    kept = [subj for idx, subj in enumerate(dedup_head) if idx not in evict_indices]
    kept_ids = {subj.number for subj in kept}
    for sid in missing:
        if len(kept) >= limit:
            break
        if sid not in kept_ids:
            kept.append(by_id[sid])
            kept_ids.add(sid)
    return kept


def summarize_subject_tracks(
    selected: Sequence[Sample],
    candidate_phases: Sequence[dict],
    *,
    limit: int = MAX_FRAME_SUBJECT_TRACKS,
) -> list[list]:
    """Build bounded `[frame, [track.summary(), ...]]` rows for displayed frames only."""
    nominated_by_frame = _nominated_subjects_by_frame(selected, candidate_phases)
    rows: list[list] = []
    for sample in selected:
        if not sample.subjects:
            continue
        chosen = _select_frame_subjects(
            sample.subjects,
            nominated_by_frame.get(sample.frame, ()),
            limit=limit,
        )
        if chosen:
            rows.append([sample.frame, [t.summary() for t in chosen]])
    return rows
