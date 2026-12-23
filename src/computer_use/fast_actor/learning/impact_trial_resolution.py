"""Edge-to-trial matching, executed ResponseWindow resolution, and competing-trial detection."""
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from ...realtime.impact import ResponseWindow
from .impact_trial_ownership import TrialEvent, _find_cross_policy_continuation_event, _matching_trial_press_indices
from .impact_trial_validation import (
    _event_conflicts_with_guard, _has_valid_press_counts, _is_dispatched_state, _is_dispatched_trial,
    _is_plain_int, _is_prediction_aligned, _observed_controls, _trial_plan_conflict, _window_from_event,
)
from .recording_types import Edge

ActiveHold = tuple[Literal['pre'], Edge] | tuple[Literal['seg'], int]


@dataclass(frozen=True)
class _DispatchedTrial:
    """One same-segment, unconsumed, aligned timed_guard press with explicit window bounds (valid or malformed)."""
    event: TrialEvent
    control: str
    companion: str | None
    down_idx: int
    partner_idx: int | None
    window: ResponseWindow | None
    plan_conflict: bool

    @property
    def observed(self) -> frozenset[str]:
        return frozenset((self.control, self.companion)) if self.companion else frozenset((self.control,))


def _active_hold_at(pre_held: dict[str, Edge], segment_edges: list[Edge], control: str, at: int) -> ActiveHold | None:
    """Return `('pre', edge)` or `('seg', idx)` for `control`'s active non-transferred hold covering `at`."""
    pre_edge = pre_held.get(control)
    active: ActiveHold | None = ('pre', pre_edge) if pre_edge is not None else None
    for i, e in enumerate(segment_edges):
        if e.key != control:
            continue
        if e.ms < at:
            if not e.down or e.transferred:
                active = None
            elif active is None or active[0] != 'pre':
                active = ('seg', i)
        elif e.ms == at and e.down and not e.transferred:
            if active is None or active[0] != 'pre':
                active = ('seg', i)
        elif e.ms == at and (not e.down or e.transferred):
            if any(
                later.ms == at and later.key == control and later.down and not later.transferred
                for later in segment_edges[i + 1:]
            ):
                active = None
    return active


def _select_control_press(
    pre_held: dict[str, Edge], segment_edges: list[Edge], control: str, *, start: int, at: int, consumed_ms: int | None,
) -> tuple[Edge | None, int | None, bool]:
    """Select the press covering `at` (pre-segment or in-segment) if held, else the latest unconsumed press."""
    active = _active_hold_at(pre_held, segment_edges, control, at)
    if active is not None:
        if active[0] == 'pre':
            return active[1], None, True
        active_idx = active[1]
        return None, active_idx, (consumed_ms is not None and segment_edges[active_idx].ms <= consumed_ms)
    fresh = [i for i, e in enumerate(segment_edges) if e.ms >= start and e.key == control and e.down and not e.transferred]
    return (None, fresh[-1], False) if fresh else (None, None, False)


def _find_coexisting_partner(segment_edges: list[Edge], down_idx: int, companion: str) -> int | None:
    """Pair a companion edge only when both controls actually coexist in dispatch order."""
    down = segment_edges[down_idx]
    candidates = []
    for i, e in enumerate(segment_edges):
        if i == down_idx or not e.down or e.transferred or e.key != companion or e.policy != down.policy or e.prediction_frame != down.prediction_frame:
            continue
        if e.origin is not None and down.origin is not None and e.origin != down.origin:
            continue
        if i < down_idx and any(not mid.down and mid.key == companion for mid in segment_edges[i + 1:down_idx]):
            continue
        if i > down_idx and any(not mid.down and mid.key == down.key for mid in segment_edges[down_idx + 1:i]):
            continue
        candidates.append(i)
    return min(candidates, key=lambda i: (abs(segment_edges[i].ms - down.ms), abs(i - down_idx)), default=None)


def _frame_from_other_segment(episode, frame: int, current_segment: int) -> bool:
    """True when recorded samples positively place `frame` in a different visual segment."""
    if not _is_plain_int(frame):
        return False
    return any(
        _is_plain_int(getattr(s, 'frame', None)) and s.frame == frame and s.segment != current_segment
        for s in episode.frames
    )


def _find_dispatched_guard_event(
    episode, down: Edge, partner: Edge | None, control: str, *, segment: int, seg_start: int, start_press_ms: int,
    segment_edges: list[Edge] | None = None, down_idx: int | None = None,
) -> TrialEvent | None:
    """Locate a matching timed_guard history entry when identity and dispatch fields do not conflict."""
    if not _is_plain_int(down.prediction_frame) or not _is_plain_int(down.policy):
        return None
    if _frame_from_other_segment(episode, down.prediction_frame, segment):
        return None
    if down.origin is not None and down.origin != 'reflex:timed_guard':
        return None
    if partner is not None and partner.origin is not None and partner.origin != 'reflex:timed_guard':
        return None
    history = episode.short.history
    event = next(
        (
            e for e in reversed(history)
            if e.get('reason') == 'timed_guard'
            and _is_plain_int(e.get('frame')) and e.get('frame') == down.prediction_frame
            and _is_plain_int(e.get('policy')) and e.get('policy') == down.policy
            and e.get('control') == control
        ),
        None,
    )
    if event is None:
        event = _find_cross_policy_continuation_event(
            history, down, control, segment_edges=segment_edges, down_idx=down_idx,
        )
    if event is None or not _is_plain_int(event.get('predicted_ms')):
        return None
    state, presses, sample_ms = event.get('state'), event.get('presses'), event.get('sample_ms')
    companion = event.get('companion') if isinstance(event.get('companion'), str) else None
    if state is not None and not _is_dispatched_state(state):
        return None
    if presses is not None and not _has_valid_press_counts(presses, control, companion):
        return None
    if sample_ms is not None and (not _is_plain_int(sample_ms) or not (seg_start <= sample_ms <= start_press_ms)):
        return None
    return event


def _match_guard_press(
    episode, segment_edges: list[Edge], down_idx: int, window: ResponseWindow,
    *, segment: int, seg_start: int, carried_over: bool,
) -> tuple[int | None, TrialEvent | None]:
    down = segment_edges[down_idx]
    partner_idx = _find_coexisting_partner(segment_edges, down_idx, window.companion) if window.companion else None
    partner = segment_edges[partner_idx] if partner_idx is not None else None
    start_press_ms = min(down.ms, partner.ms) if partner is not None else down.ms
    event = None if carried_over else _find_dispatched_guard_event(
        episode, down, partner, window.control,
        segment=segment, seg_start=seg_start, start_press_ms=start_press_ms,
        segment_edges=segment_edges, down_idx=down_idx,
    )
    return partner_idx, event


def _find_trial_press(
    pre_held: dict[str, Edge], segment_edges: list[Edge], candidate: TrialEvent, history: Sequence[TrialEvent],
    *, start: int, at: int, consumed_ms: int | None,
) -> tuple[int, bool] | None:
    """Locate the dispatched press edge belonging specifically to `candidate` without cross-trial shadowing."""
    control, companion = candidate.get('control'), candidate.get('companion')
    frame, policy = candidate.get('frame'), candidate.get('policy')
    if not isinstance(control, str) or (companion is not None and not isinstance(companion, str)):
        return None
    if not (_is_plain_int(frame) and _is_plain_int(policy)):
        return None
    matches = _matching_trial_press_indices(
        segment_edges, candidate, history, control=control, companion=companion,
    )
    if not matches:
        return None
    active = _active_hold_at(pre_held, segment_edges, control, at)
    if active is not None:
        if active[0] == 'pre':
            return None
        active_idx = active[1]
        active_carried = consumed_ms is not None and segment_edges[active_idx].ms <= consumed_ms
        if active_idx in matches:
            return active_idx, active_carried
        if active_carried:
            return None
    fresh = [i for i in matches if segment_edges[i].ms >= start]
    return (fresh[-1], False) if fresh else None


def _resolve_dispatched_trial(
    episode, pre_held: dict[str, Edge], candidate: TrialEvent, segment_edges: list[Edge], loss,
    *, segment: int, seg_start: int, start: int, consumed_ms: int | None, previous,
) -> _DispatchedTrial | None:
    """Verify physical dispatch, segment, consumption, and alignment for one explicit-bounds timed_guard."""
    explicit_bounds = 'earliest_ms' in candidate or 'latest_ms' in candidate
    window = _window_from_event(candidate)
    if window is None and not explicit_bounds:
        return None
    control, companion = candidate.get('control'), candidate.get('companion')
    if not isinstance(control, str) or (companion is not None and not isinstance(companion, str)):
        return None
    found = _find_trial_press(
        pre_held, segment_edges, candidate, episode.short.history, start=start, at=loss.at_ms, consumed_ms=consumed_ms,
    )
    if found is None or found[1]:
        return None
    down_idx = found[0]
    down = segment_edges[down_idx]
    if not _is_dispatched_trial(candidate, down, control, companion):
        return None
    partner_idx = _find_coexisting_partner(segment_edges, down_idx, companion) if companion else None
    partner = segment_edges[partner_idx] if partner_idx is not None else None
    start_press_ms = min(down.ms, partner.ms) if partner is not None else down.ms
    matched = _find_dispatched_guard_event(
        episode, down, partner, control,
        segment=segment, seg_start=seg_start, start_press_ms=start_press_ms,
        segment_edges=segment_edges, down_idx=down_idx,
    )
    if matched is not candidate or not _is_prediction_aligned(candidate, loss, previous=previous):
        return None
    plan_conflict = _trial_plan_conflict(candidate, window) if window is not None else True
    return _DispatchedTrial(
        event=candidate, control=control, companion=companion, down_idx=down_idx,
        partner_idx=partner_idx, window=window, plan_conflict=plan_conflict,
    )


def _trial_covers_at(
    segment_edges: list[Edge], down_idx: int, partner_idx: int | None, observed: frozenset[str], at: int,
) -> bool:
    end_idx = max(down_idx, partner_idx) if partner_idx is not None else down_idx
    if segment_edges[end_idx].ms > at:
        return False
    return not any(e.ms < at and not e.down and e.key in observed for e in segment_edges[end_idx + 1:])


def _has_unobserved_carried_hold(
    pre_held: dict[str, Edge], segment_edges: list[Edge], observed: frozenset[str],
    *, seg_start: int, at: int, consumed_ms: int | None,
) -> bool:
    """True when any non-observed control stayed held from before `seg_start` or `consumed_ms` across `at`."""
    held_since: dict[str, int] = {k: e.ms for k, e in pre_held.items() if k not in observed}
    if not held_since and consumed_ms is None:
        return False
    for e in segment_edges:
        if e.key in observed or e.ms > at:
            continue
        if e.ms < at:
            held_since.pop(e.key, None) if (not e.down or e.transferred) else held_since.__setitem__(e.key, e.ms)
        elif e.down and not e.transferred:
            held_since[e.key] = e.ms
    return any(
        press_ms < seg_start or (consumed_ms is not None and press_ms <= consumed_ms)
        for press_ms in held_since.values()
    )


def _collect_dispatched_trials(
    episode, pre_held: dict[str, Edge], segment_edges: list[Edge], loss,
    *, segment: int, seg_start: int, start: int, consumed_ms: int | None, previous,
) -> list[_DispatchedTrial]:
    trials, seen_edges = [], set()
    for candidate in reversed(episode.short.history):
        if candidate.get('reason') != 'timed_guard':
            continue
        resolved = _resolve_dispatched_trial(
            episode, pre_held, candidate, segment_edges, loss,
            segment=segment, seg_start=seg_start, start=start, consumed_ms=consumed_ms, previous=previous,
        )
        if resolved is None or resolved.down_idx in seen_edges:
            continue
        seen_edges.add(resolved.down_idx)
        trials.append(resolved)
    return trials


def _has_competing_trial(
    segment_edges: list[Edge], trials: list[_DispatchedTrial], chosen_down_idx: int,
    chosen_sample_ms: int | None, *, chosen_covers: bool,
) -> bool:
    """True when another physically dispatched trial did not release strictly before `chosen_sample_ms`."""
    for other in trials:
        if other.down_idx == chosen_down_idx:
            continue
        if not chosen_covers or chosen_sample_ms is None:
            return True
        other_end = max(other.down_idx, other.partner_idx) if other.partner_idx is not None else other.down_idx
        other_rel = next(
            (e.ms for e in segment_edges[other_end + 1:] if e.key in other.observed and not e.down and not e.transferred),
            None,
        )
        if other_rel is None or other_rel >= chosen_sample_ms:
            return True
    return False


def _has_other_press_covering_at(
    pre_held: dict[str, Edge], segment_edges: list[Edge], control: str, own_idx: int | None,
    *, at: int, trial_start_ms: int, consumed_ms: int | None,
) -> bool:
    """True when `control` had a different earlier press covering `at` (pre-segment, carried over, or before late start)."""
    active = _active_hold_at(pre_held, segment_edges, control, at)
    if active is None:
        return False
    if active[0] == 'pre':
        return True
    active_idx = active[1]
    if active_idx == own_idx:
        return False
    if consumed_ms is not None and segment_edges[active_idx].ms <= consumed_ms:
        return True
    return trial_start_ms > at


def _resolve_executed_trial(
    episode, pre_held: dict[str, Edge], segment_edges: list[Edge], loss, guard,
    *, segment: int, seg_start: int, start: int, consumed_ms: int | None, previous,
) -> tuple[ResponseWindow, Edge | None, int | None, bool, int | None, TrialEvent | None, bool, bool]:
    """Resolve the observed ResponseWindow and matched press/event without mixing old and new plans."""
    guard_window = ResponseWindow(
        control=guard.control, companion=guard.companion, hold_ms=guard.hold_ms,
        earliest_ms=guard.earliest_ms, latest_ms=guard.latest_ms,
    )
    pre_hold, down_idx, carried_over = _select_control_press(
        pre_held, segment_edges, guard_window.control, start=start, at=loss.at_ms, consumed_ms=consumed_ms,
    )
    dispatched = _collect_dispatched_trials(
        episode, pre_held, segment_edges, loss,
        segment=segment, seg_start=seg_start, start=start, consumed_ms=consumed_ms, previous=previous,
    )
    windowed = [t for t in dispatched if t.window is not None]
    if windowed:
        chosen = max(
            windowed,
            key=lambda t: (
                _trial_covers_at(segment_edges, t.down_idx, t.partner_idx, t.observed, loss.at_ms),
                not t.plan_conflict, t.down_idx, -abs(loss.at_ms - t.event['predicted_ms']),
            ),
        )
        obs = chosen.observed
        chosen_covers = _trial_covers_at(segment_edges, chosen.down_idx, chosen.partner_idx, obs, loss.at_ms)
        guard_active = _active_hold_at(pre_held, segment_edges, guard_window.control, loss.at_ms)
        guard_seg_idx = guard_active[1] if guard_active and guard_active[0] == 'seg' else None
        prefer_guard_trial = False
        if not chosen_covers and guard_seg_idx is not None and not carried_over and guard_seg_idx != chosen.down_idx:
            _, g_event = _match_guard_press(
                episode, segment_edges, guard_seg_idx, guard_window,
                segment=segment, seg_start=seg_start, carried_over=False,
            )
            prefer_guard_trial = g_event is not None and _is_prediction_aligned(g_event, loss, previous=previous)
        if not prefer_guard_trial:
            start_idx = min(chosen.down_idx, chosen.partner_idx) if chosen.partner_idx is not None else chosen.down_idx
            trial_start_ms = segment_edges[start_idx].ms
            same_key_covered = _has_other_press_covering_at(
                pre_held, segment_edges, chosen.control, chosen.down_idx,
                at=loss.at_ms, trial_start_ms=trial_start_ms, consumed_ms=consumed_ms,
            ) or bool(
                chosen.companion and _has_other_press_covering_at(
                    pre_held, segment_edges, chosen.companion, chosen.partner_idx,
                    at=loss.at_ms, trial_start_ms=trial_start_ms, consumed_ms=consumed_ms,
                )
            )
            guard_conflict = guard_window.control not in obs and (
                carried_over or (trial_start_ms > loss.at_ms and guard_active is not None)
            )
            extra_overlap = (
                same_key_covered or guard_conflict
                or _has_unobserved_carried_hold(
                    pre_held, segment_edges, obs, seg_start=seg_start, at=loss.at_ms, consumed_ms=consumed_ms,
                )
                or _has_competing_trial(
                    segment_edges, dispatched, chosen.down_idx, chosen.event['sample_ms'], chosen_covers=chosen_covers,
                )
            )
            return chosen.window, None, chosen.down_idx, False, chosen.partner_idx, chosen.event, chosen.plan_conflict, extra_overlap

    if pre_hold is not None:
        return guard_window, pre_hold, None, True, None, None, False, False
    if down_idx is None:
        has_malformed = any(t.window is None for t in dispatched)
        return guard_window, None, None, False, None, None, False, has_malformed
    partner_idx, event = _match_guard_press(
        episode, segment_edges, down_idx, guard_window, segment=segment, seg_start=seg_start, carried_over=carried_over,
    )
    guard_obs = _observed_controls(guard_window)
    chosen_covers = _trial_covers_at(segment_edges, down_idx, partner_idx, guard_obs, loss.at_ms)
    chosen_sample_ms = event['sample_ms'] if (event is not None and _is_plain_int(event.get('sample_ms'))) else None
    extra_overlap = (
        _has_unobserved_carried_hold(
            pre_held, segment_edges, guard_obs, seg_start=seg_start, at=loss.at_ms, consumed_ms=consumed_ms,
        )
        or _has_competing_trial(
            segment_edges, dispatched, down_idx, chosen_sample_ms, chosen_covers=chosen_covers,
        )
    )
    return (
        guard_window, None, down_idx, carried_over, partner_idx, event,
        bool(event and _event_conflicts_with_guard(event, guard)), extra_overlap,
    )
