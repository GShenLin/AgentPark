"""Hold ownership, multi-beat role tracking, attribution, and parent-followup linkage for ChunkRunner."""
from __future__ import annotations

from collections import OrderedDict

from .chunk_state import ActiveChunkState

_MAX_TRACKED_INTERCEPTS = 32


class ChunkHoldTracker:
    """Track per-control hold owners, primary step roles, and exact intercept->after_clear linkage."""

    def __init__(self) -> None:
        self._held_reflexes: dict[str, tuple[ActiveChunkState | None, ActiveChunkState | None]] = {}
        self._held_roles: dict[str, tuple[ActiveChunkState, tuple[int, str]]] = {}
        self._popped_hold_roles: dict[str, tuple[ActiveChunkState, tuple[int, str]]] = {}
        self._intercepts: OrderedDict[tuple[int, int], ActiveChunkState] = OrderedDict()

    def clear_intercepts(self) -> None:
        self._intercepts.clear()

    def clear_popped_roles(self) -> None:
        self._popped_hold_roles.clear()

    def register_intercept(self, state: ActiveChunkState) -> None:
        event = state.event
        if state.reason != 'intercept' or event is None:
            return
        policy = event.get('policy')
        frame = event.get('frame')
        if policy is None or frame is None:
            return
        key = (policy, frame)
        self._intercepts[key] = state
        self._intercepts.move_to_end(key)
        while len(self._intercepts) > _MAX_TRACKED_INTERCEPTS:
            self._intercepts.popitem(last=False)

    def resolve_followup_parent(self, event: dict | None) -> ActiveChunkState | None:
        if event is None:
            return None
        policy = event.get('policy')
        response_frame = event.get('response_frame')
        if policy is None or response_frame is None:
            return None
        return self._intercepts.get((policy, response_frame))

    @staticmethod
    def was_transferred(state: ActiveChunkState) -> bool:
        if state.event is None:
            return False
        yielded = state.event.get('yielded')
        return isinstance(yielded, dict) and 'transferred_to_player' in yielded.values()

    @staticmethod
    def mark_parent_transferred(event: dict | None, parent: ActiveChunkState,
                                *, reason: str = 'transferred_to_player') -> None:
        if event is None:
            return
        event['state'] = 'cancelled'
        event['blocked_by'] = reason
        if parent.event is not None and 'frame' in parent.event:
            event['blocked_by_frame'] = parent.event['frame']

    def cancel_unstarted_followup(self, active_reflex: ActiveChunkState | None,
                                  participant: ActiveChunkState, *,
                                  reason: str = 'transferred_to_player') -> ActiveChunkState | None:
        """Cancel an active after_clear only when linked to this exact participant before its first press."""
        if (active_reflex is None
                or active_reflex.reason != 'after_clear'
                or active_reflex.parent_reflex is not participant
                or active_reflex.has_dispatched_press):
            return None
        self.mark_parent_transferred(active_reflex.event, participant, reason=reason)
        return active_reflex

    def set_owner(self, key: str, reflex: ActiveChunkState | None, *,
                  participant: ActiveChunkState | None = None) -> None:
        hold_participant = reflex if participant is None else participant
        self._popped_hold_roles.pop(key, None)
        if reflex is None and hold_participant is None:
            self._held_reflexes.pop(key, None)
            self._held_roles.pop(key, None)
            return
        self._held_reflexes[key] = (reflex, hold_participant)
        role_info = hold_participant.active_step_roles.get(key) if hold_participant is not None else None
        if hold_participant is not None and role_info is not None:
            self._held_roles[key] = (hold_participant, role_info)
        else:
            self._held_roles.pop(key, None)

    def owner(self, key: str) -> tuple[ActiveChunkState | None, ActiveChunkState | None]:
        return self._held_reflexes.get(key, (None, None))

    def pop_owner(self, key: str) -> tuple[ActiveChunkState | None, ActiveChunkState | None]:
        held_role = self._held_roles.pop(key, None)
        if held_role is not None:
            self._popped_hold_roles[key] = held_role
        else:
            self._popped_hold_roles.pop(key, None)
        return self._held_reflexes.pop(key, (None, None))

    def sync_active_roles(self, state: ActiveChunkState,
                          resolved_roles: dict[str, tuple[int, str]]) -> None:
        if not resolved_roles or not self._held_roles:
            return
        for ctrl, role_info in resolved_roles.items():
            held = self._held_roles.get(ctrl)
            if held is not None and held[0] is state:
                self._held_roles[ctrl] = (state, role_info)

    def _resolve_yield_role(self, state: ActiveChunkState, key: str, reason: str,
                            active_reflex: ActiveChunkState | None) -> tuple[int, str] | None:
        if reason == 'transferred_to_player':
            popped = self._popped_hold_roles.pop(key, None)
            if popped is not None and popped[0] is state:
                return popped[1]
            held = self._held_roles.get(key)
            if held is not None and held[0] is state:
                return held[1]
            if state is active_reflex:
                return state.active_step_roles.get(key)
            return None
        if state is active_reflex:
            return state.active_step_roles.get(key)
        return None

    def record_yield(self, key: str, reason: str, *, state: ActiveChunkState | None,
                     active_reflex: ActiveChunkState | None, at: float | None = None) -> bool:
        """A requested or held reflex input may be occupied or transferred. Never count it as a press."""
        if state is None or state.event is None:
            return False
        event = state.event
        raw_added = False
        if key not in event.get('yielded', {}):
            event['yielded'] = {**event.get('yielded', {}), key: reason}
            raw_added = True
        if state.step_roles:
            role_info = self._resolve_yield_role(state, key, reason, active_reflex)
            if role_info is not None and role_info[1] == 'primary':
                beat_index = role_info[0]
                if beat_index == 0 and (at is None or not state.beat0_expired(at)):
                    state.first_beat_yielded = True
                prior = event.get('primary_yielded')
                entries = prior if isinstance(prior, list) else []
                if not any(isinstance(item, dict) and item.get('beat') == beat_index for item in entries):
                    event['primary_yielded'] = [*entries, {'beat': beat_index, 'control': key, 'reason': reason}]
        return raw_added

    @staticmethod
    def record_press(key: str, *, origin: str, reflex: ActiveChunkState | None,
                     active_reflex: ActiveChunkState | None, base: ActiveChunkState | None,
                     press_ms: int | None = None) -> None:
        if reflex is not None and reflex is active_reflex:
            if origin == f'reflex:{reflex.reason}':
                reflex.dispatched_presses[key] = reflex.dispatched_presses.get(key, 0) + 1
                if reflex.first_press_ms is None and press_ms is not None:
                    reflex.first_press_ms = press_ms
                reflex.mark_press_completed(key)
                if reflex.event:
                    counts = reflex.event['presses']
                    counts[key] = counts.get(key, 0) + 1
                    role_info = reflex.active_step_roles.get(key)
                    if role_info is not None and role_info[1] == 'primary':
                        prim = reflex.event.get('primary_presses') or {}
                        reflex.event['primary_presses'] = {**prim, key: prim.get(key, 0) + 1}
                        beats_hit = reflex.event.get('primary_beats') or []
                        if role_info[0] not in beats_hit:
                            reflex.event['primary_beats'] = [*beats_hit, role_info[0]]
            elif origin == 'shared':
                reflex.dispatched_presses[key] = reflex.dispatched_presses.get(key, 0) + 1
                if reflex.first_press_ms is None and press_ms is not None:
                    reflex.first_press_ms = press_ms
                if reflex.event:
                    shared = reflex.event.get('shared_presses', {})
                    reflex.event['shared_presses'] = {**shared, key: shared.get(key, 0) + 1}
            return
        if (reflex is None and origin in ('chunk', 'shared') and active_reflex is None
                and base is not None and base.admitted):
            base.dispatched_presses[key] = base.dispatched_presses.get(key, 0) + 1
            if base.first_press_ms is None and press_ms is not None:
                base.first_press_ms = press_ms
            if origin == 'chunk' and base.admission:
                counts = base.admission['presses']
                counts[key] = counts.get(key, 0) + 1
