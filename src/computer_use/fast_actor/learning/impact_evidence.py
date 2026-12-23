"""Correlate intervention edges with one measured resource drop, never a guessed attack name."""
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from ...realtime.impact import ImpactEvidence, MAX_PREDICTION_ERROR_MS, ResponseWindow
from .attribution import shared_window
from .impact_trial_ownership import (
    TrialEvent,
    _corroborates_cross_policy_continuation,
    _count_attributed_presses_through,
    _has_other_dispatched_trial_for_edge,
)
from .impact_trial_resolution import _active_hold_at, _resolve_executed_trial
from .impact_trial_validation import (
    _can_verify_parent,
    _extract_descriptive_prediction,
    _has_role_press_conflict,
    _has_trial_yield,
    _is_plain_int,
    _is_prediction_aligned,
    _observed_controls,
    _valid_parent_key,
)
from .recording_types import Edge

# Matches motor_learning preemption window for movement keys released at guard onset.
PREEMPT_RELEASE_GRACE_MS = 40
TrialIdentity = tuple[str | None, int, int | None]


def _partition_edges(
    episode, seg_start: int, confirmed_ms: int,
) -> tuple[dict[str, Edge], list[Edge], list[tuple[int, Edge]]]:
    """Split chronological edges into pre-segment active holds, segment edges, and orphan releases."""
    pre_held: dict[str, Edge] = {}
    segment_edges: list[Edge] = []
    orphan_ends: list[tuple[int, Edge]] = []
    known_held: set[str] = set()
    for edge in episode.edges:
        if edge.ms > confirmed_ms:
            break
        if edge.key == 'move_relative':
            continue
        if edge.ms < seg_start:
            if edge.down and not edge.transferred:
                pre_held[edge.key] = edge
                known_held.add(edge.key)
            else:
                pre_held.pop(edge.key, None)
                known_held.discard(edge.key)
        else:
            idx = len(segment_edges)
            segment_edges.append(edge)
            if edge.down and not edge.transferred:
                known_held.add(edge.key)
            elif edge.key in known_held:
                known_held.discard(edge.key)
            else:
                orphan_ends.append((idx, edge))
    return pre_held, segment_edges, orphan_ends


def _is_independent_observed_press(
    e: Edge,
    trial_identity: TrialIdentity,
    *,
    event: TrialEvent | None = None,
    history: Sequence[TrialEvent] = (),
    attributed_counts: dict[str, int] | None = None,
) -> bool:
    """True when a later down-edge on an observed key does not belong to the chosen trial itself."""
    if not e.down:
        return False
    origin, policy, frame = trial_identity
    if origin == 'reflex:timed_guard' and frame is not None:
        if e.origin != 'reflex:timed_guard' or e.transferred or e.prediction_frame != frame:
            return True
        if not _is_plain_int(e.policy) or e.policy < policy:
            return True
        next_count = (attributed_counts.get(e.key, 0) if attributed_counts is not None else 0) + 1
        if _has_other_dispatched_trial_for_edge(history, event, frame, e.key, e.policy):
            return True
        if e.policy == policy:
            if attributed_counts is not None:
                attributed_counts[e.key] = next_count
            return False
        if not _corroborates_cross_policy_continuation(event, policy=policy, frame=frame, key=e.key, next_count=next_count):
            return True
        if attributed_counts is not None:
            attributed_counts[e.key] = next_count
        return False
    return e.origin == 'reflex:timed_guard' and e.prediction_frame is not None


def _has_edge_overlap(
    pre_held: dict[str, Edge], segment_edges: list[Edge], orphan_ends: list[tuple[int, Edge]],
    observed_controls: frozenset[str],
    *, overlap_start_idx: int, overlap_start_ms: int, end_idx: int, at: int, carried_over: bool,
    trial_identity: TrialIdentity, event: TrialEvent | None = None, history: Sequence[TrialEvent] = (),
) -> bool:
    if carried_over:
        return True
    held_other: set[str] = {k for k in pre_held if k not in observed_controls}
    pre_observed_held: set[str] = {k for k in pre_held if k in observed_controls}
    origin, policy, frame = trial_identity
    attributed_counts = (
        _count_attributed_presses_through(
            segment_edges, end_idx, observed_controls, policy=policy, frame=frame, event=event, history=history,
        )
        if origin == 'reflex:timed_guard' and frame is not None else {}
    )
    transfer_floor_ms = min(overlap_start_ms, at)
    for i, e in enumerate(segment_edges):
        if e.transferred and (i >= overlap_start_idx or e.ms >= transfer_floor_ms):
            return True
        if e.key in observed_controls:
            if i < overlap_start_idx and (not e.down or e.transferred):
                pre_observed_held.discard(e.key)
            if i > end_idx and _is_independent_observed_press(
                e, trial_identity, event=event, history=history, attributed_counts=attributed_counts,
            ):
                return True
            continue
        if i < overlap_start_idx:
            (held_other.add if e.down else held_other.discard)(e.key)
        elif e.down:
            return True
        elif e.ms < at and e.ms <= overlap_start_ms + PREEMPT_RELEASE_GRACE_MS:
            held_other.discard(e.key)
    if held_other or pre_observed_held:
        return True
    for i, e in orphan_ends:
        if e.ms >= at:
            return True
        if e.key not in observed_controls and i >= overlap_start_idx and e.ms > overlap_start_ms + PREEMPT_RELEASE_GRACE_MS:
            return True
    return False


def _find_hold_release_ms(
    segment_edges: list[Edge], active_keys: set[str], *, start_idx: int = 0,
    key_min_idx: dict[str, int] | None = None, key_min_ms: dict[str, int] | None = None,
) -> int | None:
    """Return the first physical release of an owned key before handoff terminates its ownership."""
    owned = set(active_keys)
    min_idx = key_min_idx or {}
    min_ms = key_min_ms or {}
    for i in range(start_idx, len(segment_edges)):
        if not owned:
            return None
        e = segment_edges[i]
        if e.key not in owned:
            continue
        if i < min_idx.get(e.key, 0) or e.ms < min_ms.get(e.key, 0):
            continue
        if e.transferred:
            owned.discard(e.key)
            continue
        if not e.down:
            return e.ms
    return None


def _has_player_uncertainty(player_trace, since: int, until: int) -> bool:
    """Retain uncertainty when player monitoring saw activity, gaps, or lags behind `until`."""
    if player_trace is None:
        return False
    trace, through = player_trace.read(since, until, limit=80)
    return through < until or shared_window(trace, since, until)


def _capture_pre_segment_hold(
    pre_held: dict[str, Edge], segment_edges: list[Edge], pre_hold: Edge,
    window: ResponseWindow, at: int, result: dict[str, Any],
) -> ImpactEvidence:
    """Record a control physically held across the segment boundary without migrating old trials or parents."""
    partner_hold = _active_hold_at(pre_held, segment_edges, window.companion, at) if window.companion else None
    if window.companion and partner_hold is None:
        result['missing_companion'] = True
    partner_ms = (
        partner_hold[1].ms if partner_hold and partner_hold[0] == 'pre'
        else segment_edges[partner_hold[1]].ms if partner_hold else pre_hold.ms
    )
    result['press_lead_ms'] = at - max(pre_hold.ms, partner_ms)
    owned = {window.control}
    min_ms = {window.control: at}
    min_idx: dict[str, int] = {}
    if partner_hold is not None:
        owned.add(window.companion)
        if partner_hold[0] == 'pre':
            min_ms[window.companion] = at
        else:
            min_idx[window.companion] = partner_hold[1] + 1
    release = _find_hold_release_ms(segment_edges, owned, key_min_idx=min_idx, key_min_ms=min_ms)
    if release is not None:
        result['release_lead_ms'] = at - release
    result['overlap'] = True
    return ImpactEvidence(response=window, **result)


def capture_intervention(episode, sample, guard):
    """Called at confirmation while the writer is locked. Do not decode or store frames here."""
    loss = sample.loss
    at = loss.at_ms
    seg_start = next((s.ms for s in episode.frames if s.segment == sample.segment), at)
    prior_losses = [
        s.loss for s in episode.frames
        if s.segment == sample.segment and s.loss and s.loss.decline_from is None and s.loss.at_ms < at
    ]
    previous = max(prior_losses, key=lambda item: item.at_ms) if prior_losses else None
    consumed_ms = max((item.confirmed_ms for item in prior_losses), default=None)
    start = max(at - 2300, seg_start, consumed_ms + 1) if consumed_ms is not None else max(at - 2300, seg_start)
    result = dict(
        key=uuid4().hex, before=loss.before, after=loss.after,
        gap_ms=at - previous.at_ms if previous else None,
        reaction_ms=max(0, round(episode.ages[-1])) if episode.ages else 0,
    )
    if guard is None:
        return ImpactEvidence(response=None, **result)
    inputs_truncated = bool(getattr(episode, 'inputs_truncated', False))
    pre_held, segment_edges, orphan_ends = _partition_edges(episode, seg_start, loss.confirmed_ms)
    window, pre_hold, down_idx, carried_over, partner_idx, event, plan_conflict, extra_overlap = _resolve_executed_trial(
        episode, pre_held, segment_edges, loss, guard,
        segment=sample.segment, seg_start=seg_start, start=start, consumed_ms=consumed_ms, previous=previous,
    )
    if pre_hold is not None:
        return _capture_pre_segment_hold(pre_held, segment_edges, pre_hold, window, at, result)
    if down_idx is None:
        observed_controls = _observed_controls(window)
        missing_down_cover = any(e.key in observed_controls and e.ms >= at for _, e in orphan_ends)
        transferred_in_window = any(e.transferred and e.ms >= min(start, at) for e in segment_edges)
        result['overlap'] = (
            inputs_truncated or extra_overlap or missing_down_cover or transferred_in_window
            or _has_player_uncertainty(episode.player_trace, min(start, at), loss.confirmed_ms)
        )
        return ImpactEvidence(response=window, **result)

    observed_controls = _observed_controls(window)
    down = segment_edges[down_idx]
    start_idx = end_idx = down_idx
    partner = segment_edges[partner_idx] if partner_idx is not None else None
    if window.companion:
        if partner_idx is not None:
            start_idx, end_idx = (partner_idx, down_idx) if partner_idx < down_idx else (down_idx, partner_idx)
        elif not (plan_conflict and event is not None and event.get('companion') is None):
            result['missing_companion'] = True
    result['press_lead_ms'] = at - segment_edges[end_idx].ms
    active_keys = {window.control, window.companion} if (window.companion and partner_idx is not None) else {window.control}
    release = _find_hold_release_ms(segment_edges, active_keys, start_idx=end_idx + 1)
    if release is not None:
        result['release_lead_ms'] = at - release
    overlap_start_idx = down_idx if (partner is not None and partner.ms < start <= down.ms) else start_idx
    overlap_start_ms = segment_edges[overlap_start_idx].ms
    trial_policy = event['policy'] if (event is not None and _is_plain_int(event.get('policy'))) else down.policy
    edge_overlap = _has_edge_overlap(
        pre_held, segment_edges, orphan_ends, observed_controls, overlap_start_idx=overlap_start_idx,
        overlap_start_ms=overlap_start_ms, end_idx=end_idx, at=at, carried_over=carried_over,
        trial_identity=(down.origin, trial_policy, down.prediction_frame),
        event=event, history=episode.short.history,
    )
    player_overlap = _has_player_uncertainty(episode.player_trace, min(overlap_start_ms, at), loss.confirmed_ms)
    role_conflict = bool(event is not None and (_has_trial_yield(event) or _has_role_press_conflict(event, window.control)))
    result['overlap'] = inputs_truncated or edge_overlap or player_overlap or plan_conflict or extra_overlap or role_conflict
    if event is not None and _is_prediction_aligned(event, loss, previous=previous):
        verified = _can_verify_parent(
            event, down, partner, window, overlap=result['overlap'],
            missing_companion=result.get('missing_companion', False), plan_conflict=plan_conflict,
        )
        result.update(_extract_descriptive_prediction(
            event, at, parent_key=_valid_parent_key(event.get('impact_key')) if verified else None,
        ))
    return ImpactEvidence(response=window, **result)
