"""Shared trial-to-edge ownership corroboration across same-policy and cross-policy multi-beat continuations."""
from collections.abc import Sequence
from typing import Any

from .impact_trial_validation import _is_dispatched_state, _is_plain_int
from .recording_types import Edge

TrialEvent = dict[str, Any]


def _has_other_dispatched_trial_for_edge(
    history: Sequence[TrialEvent], chosen_event: TrialEvent | None, frame: int, key: str, policy: int,
) -> bool:
    """True when another dispatched timed_guard trial for `frame` could own an edge on `key` at `policy`."""
    for other in history:
        if other is chosen_event or other.get('reason') != 'timed_guard':
            continue
        if not (_is_plain_int(other.get('frame')) and other['frame'] == frame):
            continue
        if not _is_dispatched_state(other.get('state')):
            continue
        other_policy = other.get('policy')
        if not (_is_plain_int(other_policy) and other_policy <= policy):
            continue
        other_presses = other.get('presses')
        if isinstance(other_presses, dict) and _is_plain_int(other_presses.get(key)) and other_presses[key] > 0:
            return True
    return False


def _corroborates_cross_policy_continuation(
    event: TrialEvent | None, *, policy: int, frame: int, key: str, next_count: int,
) -> bool:
    """Require complete multi-beat trial corroboration before treating a cross-policy edge as the same trial."""
    if event is None or not _is_dispatched_state(event.get('state')):
        return False
    if not (_is_plain_int(event.get('frame')) and event['frame'] == frame):
        return False
    if not (_is_plain_int(event.get('policy')) and event['policy'] == policy):
        return False
    beats = event.get('beats')
    if not (_is_plain_int(beats) and beats >= 2):
        return False
    primary_beats = event.get('primary_beats')
    if not isinstance(primary_beats, (list, tuple)) or not all(_is_plain_int(b) and 0 <= b < beats for b in primary_beats):
        return False
    if 0 not in primary_beats or not any(b >= 1 for b in primary_beats):
        return False
    presses = event.get('presses')
    if not isinstance(presses, dict):
        return False
    recorded = presses.get(key)
    if not (_is_plain_int(recorded) and next_count <= recorded):
        return False
    if 'primary_presses' in event:
        primary_presses = event['primary_presses']
        if not isinstance(primary_presses, dict):
            return False
        if not all(
            isinstance(k, str) and _is_plain_int(v) and v > 0
            and _is_plain_int(presses.get(k)) and presses[k] >= v
            for k, v in primary_presses.items()
        ):
            return False
        if sum(primary_presses.values()) < 2:
            return False
    return True


def _edge_belongs_to_trial(
    e: Edge, candidate: TrialEvent, history: Sequence[TrialEvent], *, prior_key_presses: int,
) -> bool:
    """True when down-edge `e` is corroborated as a beat press belonging to `candidate`."""
    if not e.down or e.transferred or e.origin != 'reflex:timed_guard':
        return False
    frame, policy = candidate.get('frame'), candidate.get('policy')
    if not (_is_plain_int(frame) and _is_plain_int(policy)):
        return False
    if e.prediction_frame != frame or not _is_plain_int(e.policy) or e.policy < policy:
        return False
    if e.policy == policy:
        return True
    if _has_other_dispatched_trial_for_edge(history, candidate, frame, e.key, e.policy):
        return False
    return _corroborates_cross_policy_continuation(
        candidate, policy=policy, frame=frame, key=e.key, next_count=prior_key_presses + 1,
    )


def _matching_trial_press_indices(
    segment_edges: list[Edge], candidate: TrialEvent, history: Sequence[TrialEvent], *, control: str, companion: str | None,
) -> list[int]:
    """Return segment-edge indices of `control` down-edges corroborated as belonging to `candidate`."""
    observed = frozenset((control, companion)) if companion else frozenset((control,))
    key_presses: dict[str, int] = {}
    matches: list[int] = []
    for i, e in enumerate(segment_edges):
        if e.key not in observed or not e.down or e.transferred:
            continue
        prior = key_presses.get(e.key, 0)
        if not _edge_belongs_to_trial(e, candidate, history, prior_key_presses=prior):
            continue
        key_presses[e.key] = prior + 1
        if e.key == control:
            matches.append(i)
    return matches


def _find_cross_policy_continuation_event(
    history: Sequence[TrialEvent], down: Edge, control: str,
    *, segment_edges: list[Edge] | None = None, down_idx: int | None = None,
) -> TrialEvent | None:
    """Locate a corroborated earlier-policy multi-beat timed_guard trial owning cross-policy edge `down`."""
    if down.origin != 'reflex:timed_guard':
        return None
    for candidate in reversed(history):
        if candidate.get('reason') != 'timed_guard' or candidate.get('control') != control:
            continue
        cand_frame, cand_policy = candidate.get('frame'), candidate.get('policy')
        if not (_is_plain_int(cand_frame) and cand_frame == down.prediction_frame):
            continue
        if not (_is_plain_int(cand_policy) and cand_policy < down.policy):
            continue
        if _has_other_dispatched_trial_for_edge(history, candidate, cand_frame, control, down.policy):
            continue
        cand_comp = candidate.get('companion') if isinstance(candidate.get('companion'), str) else None
        if segment_edges is not None and down_idx is not None:
            if down_idx not in _matching_trial_press_indices(
                segment_edges, candidate, history, control=control, companion=cand_comp,
            ):
                continue
        elif not _corroborates_cross_policy_continuation(
            candidate, policy=cand_policy, frame=cand_frame, key=control, next_count=2,
        ):
            continue
        return candidate
    return None


def _count_attributed_presses_through(
    segment_edges: list[Edge], end_idx: int, observed_controls: frozenset[str],
    *, policy: int, frame: int, event: TrialEvent | None, history: Sequence[TrialEvent],
) -> dict[str, int]:
    """Count down-edges on `observed_controls` through `end_idx` attributed to the chosen timed_guard trial."""
    counts: dict[str, int] = {}
    for e in segment_edges[:end_idx + 1]:
        if not e.down or e.transferred or e.key not in observed_controls:
            continue
        if e.origin != 'reflex:timed_guard' or e.prediction_frame != frame:
            continue
        if not _is_plain_int(e.policy) or e.policy < policy:
            continue
        prior = counts.get(e.key, 0)
        if e.policy == policy:
            if not _has_other_dispatched_trial_for_edge(history, event, frame, e.key, e.policy):
                counts[e.key] = prior + 1
        elif (
            not _has_other_dispatched_trial_for_edge(history, event, frame, e.key, e.policy)
            and _corroborates_cross_policy_continuation(event, policy=policy, frame=frame, key=e.key, next_count=prior + 1)
        ):
            counts[e.key] = prior + 1
    return counts
