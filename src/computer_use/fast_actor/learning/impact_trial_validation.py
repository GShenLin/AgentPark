"""Structured validation of timed_guard trial identity, plan bounds, role fields, and parent corroboration."""
from ...realtime.horizon_contracts import trial_primary_yield_counts
from ...realtime.impact import MAX_PREDICTION_ERROR_MS, ResponseWindow

_DISPATCHED_GUARD_STATES = frozenset({'active', 'finished', 'interrupted'})
_HEX32_CHARS = frozenset('0123456789abcdef')


def _is_plain_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_dispatched_state(state) -> bool:
    return isinstance(state, str) and state in _DISPATCHED_GUARD_STATES


def _valid_parent_key(value) -> str | None:
    """Accept only the strict 32-char lowercase hex parent key contract; never rewrite or guess."""
    if isinstance(value, str) and len(value) == 32 and all(ch in _HEX32_CHARS for ch in value):
        return value
    return None


def _observed_controls(window: ResponseWindow) -> frozenset[str]:
    return frozenset((window.control, window.companion)) if window.companion else frozenset((window.control,))


def _has_positive_press_count(presses, control: str) -> bool:
    if not isinstance(presses, dict):
        return False
    count = presses.get(control)
    return _is_plain_int(count) and count > 0


def _has_valid_press_counts(presses, control: str, companion: str | None) -> bool:
    if not _has_positive_press_count(presses, control):
        return False
    return companion is None or companion not in presses or _has_positive_press_count(presses, companion)


def _has_role_press_conflict(event: dict, control: str) -> bool:
    """True when declared primary-role press/beat fields contradict beat-0 `control` corroboration."""
    if 'primary_presses' in event:
        recorded = event['primary_presses']
        presses = event.get('presses')
        if not isinstance(recorded, dict) or not isinstance(presses, dict):
            return True
        role_count = recorded.get(control)
        raw_count = presses.get(control)
        if not (_is_plain_int(role_count) and role_count > 0):
            return True
        if not (_is_plain_int(raw_count) and raw_count >= role_count):
            return True
    if 'primary_beats' in event:
        beats = event['primary_beats']
        if not isinstance(beats, (list, tuple)) or not any(_is_plain_int(b) and b == 0 for b in beats):
            return True
    return 'primary_yielded' in event and not isinstance(event['primary_yielded'], list)


def _has_trial_yield(event: dict | None) -> bool:
    """True when raw `yielded` or official primary-role yield records report a yield conflict."""
    if event is None:
        return False
    if event.get('yielded'):
        return True
    if 'primary_yielded' in event:
        if not isinstance(event['primary_yielded'], list):
            return True
        return bool(trial_primary_yield_counts(event))
    return False


def _has_valid_lead_ms(event: dict) -> bool:
    return 'lead_ms' in event and _is_plain_int(event['lead_ms']) and event['lead_ms'] >= 0


def _has_valid_move_field(event: dict) -> bool:
    if 'move' not in event:
        return False
    move = event['move']
    return move is None or _is_plain_int(move)


def _window_from_event(event: dict) -> ResponseWindow | None:
    """Reconstruct the exact scheduled ResponseWindow when the trial carries all plan fields."""
    control, companion = event.get('control'), event.get('companion')
    hold_ms, earliest_ms, latest_ms = event.get('hold_ms'), event.get('earliest_ms'), event.get('latest_ms')
    if not isinstance(control, str) or (companion is not None and not isinstance(companion, str)):
        return None
    if not (_is_plain_int(hold_ms) and _is_plain_int(earliest_ms) and _is_plain_int(latest_ms)):
        return None
    if hold_ms <= 0 or latest_ms < 0 or earliest_ms < latest_ms or control == companion:
        return None
    try:
        return ResponseWindow(
            control=control, companion=companion, hold_ms=hold_ms, earliest_ms=earliest_ms, latest_ms=latest_ms,
        )
    except ValueError:
        return None


def _trial_plan_conflict(event: dict, window: ResponseWindow) -> bool:
    """Detect internal inconsistency between a trial's scheduled lead request and its own bounds."""
    lead_ms = event.get('lead_ms')
    if lead_ms is None:
        return False
    if not _is_plain_int(lead_ms) or lead_ms < 0:
        return True
    return not (window.latest_ms <= lead_ms <= window.earliest_ms)


def _is_prediction_aligned(event, loss, *, previous) -> bool:
    frame, predicted_ms = event.get('frame'), event.get('predicted_ms')
    if not (_is_plain_int(frame) and _is_plain_int(predicted_ms)) or frame >= loss.frame:
        return False
    sample_ms = event.get('sample_ms')
    if sample_ms is not None and (not _is_plain_int(sample_ms) or sample_ms >= loss.at_ms):
        return False
    error_ms = loss.at_ms - predicted_ms
    if abs(error_ms) > MAX_PREDICTION_ERROR_MS:
        return False
    if previous is not None:
        before_previous = frame < previous.frame and (sample_ms is None or sample_ms < previous.at_ms)
        if before_previous and abs(error_ms) >= abs(previous.at_ms - predicted_ms):
            return False
    return True


def _is_dispatched_trial(event: dict, down, control: str, companion: str | None = None) -> bool:
    """True when edge and trial history carry full production dispatch corroboration."""
    if down.origin != 'reflex:timed_guard' or not _is_dispatched_state(event.get('state')):
        return False
    if not _is_plain_int(event.get('sample_ms')):
        return False
    return _has_valid_press_counts(event.get('presses'), control, companion)


def _event_conflicts_with_guard(event: dict, guard) -> bool:
    """Detect explicit plan mismatch or malformed/null plan declaration against confirmation `guard`."""
    if event.get('control') != guard.control or event.get('companion') != guard.companion:
        return True
    hold_ms, earliest_ms, latest_ms = event.get('hold_ms'), event.get('earliest_ms'), event.get('latest_ms')
    if 'hold_ms' in event and (not _is_plain_int(hold_ms) or hold_ms <= 0 or hold_ms != guard.hold_ms):
        return True
    if 'earliest_ms' in event or 'latest_ms' in event:
        if _window_from_event(event) is None:
            return True
        if earliest_ms != guard.earliest_ms or latest_ms != guard.latest_ms:
            return True
    lead_ms = event.get('lead_ms')
    if lead_ms is not None:
        if not _is_plain_int(lead_ms) or lead_ms < 0:
            return True
        if not (guard.latest_ms <= lead_ms <= guard.earliest_ms):
            return True
    return False


def _can_verify_parent(
    event, down, partner, window: ResponseWindow, *, overlap: bool, missing_companion: bool, plan_conflict: bool,
) -> bool:
    """Require complete, internally consistent production corroboration before parent supersession."""
    if overlap or missing_companion or plan_conflict or _has_trial_yield(event):
        return False
    if _has_role_press_conflict(event, window.control):
        return False
    if not _is_dispatched_trial(event, down, window.control, window.companion):
        return False
    if not _has_valid_move_field(event) or not _has_valid_lead_ms(event):
        return False
    if not (window.latest_ms <= event['lead_ms'] <= window.earliest_ms):
        return False
    if _valid_parent_key(event.get('impact_key')) is None:
        return False
    return not (window.companion and (partner is None or partner.origin != 'reflex:timed_guard'))


def _extract_descriptive_prediction(event: dict, at: int, *, parent_key: str | None) -> dict:
    """Extract only causally verified, validly typed descriptive fields without fabricating values."""
    move = event.get('move')
    lead_ms = event.get('lead_ms')
    return dict(
        predicted_move=move if _has_valid_move_field(event) else None,
        predicted_frame=event['frame'],
        parent_key=_valid_parent_key(parent_key),
        predicted_error_ms=at - event['predicted_ms'],
        previous_request_ms=lead_ms if _has_valid_lead_ms(event) else None,
    )
