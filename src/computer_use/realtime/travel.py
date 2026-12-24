"""Actor-directed movement across visual reviews, measured at the single input writer."""
from __future__ import annotations

from collections import deque
from math import ceil
from statistics import median


def timing_hint(delays, remaining_ms):
    """Recent observed response latency rather than a fixed duration for every environment."""
    if not delays:
        return None
    recent = sorted(delays[-12:])
    midpoint = round(median(recent))
    result = dict(samples=len(recent), median_ms=midpoint, p90_ms=recent[ceil(.9*len(recent))-1])
    if remaining_ms is not None:
        result['estimated_wait_after_release_ms'] = max(0, midpoint-remaining_ms)
    return result


def copy_stillness_event(event: dict) -> dict:
    copied = dict(event, presses=dict(event['presses']))
    if 'keys' in event:
        copied['keys'] = list(event['keys'])
    if 'yielded' in event:
        copied['yielded'] = dict(event['yielded'])
    if 'sector_flow_px' in event:
        copied['sector_flow_px'] = list(event['sector_flow_px'])
    return copied


def _partition_reflex_edges(edges: list[dict], prev_cutoff: float, limit: float) -> tuple[dict, dict]:
    in_presses: dict[str, int] = {}
    in_continued: list[str] = []
    in_yielded: dict[str, str] = {}
    after_presses: dict[str, int] = {}
    after_continued: list[str] = []
    after_yielded: dict[str, str] = {}
    for edge in edges:
        at = edge['at']
        if at <= prev_cutoff:
            continue
        kind, control = edge['kind'], edge['control']
        in_window = at <= limit
        if kind == 'press':
            target = in_presses if in_window else after_presses
            target[control] = target.get(control, 0) + 1
        elif kind == 'continued':
            target_list = in_continued if in_window else after_continued
            if control not in target_list:
                target_list.append(control)
        elif kind == 'yielded':
            target_map = in_yielded if in_window else after_yielded
            target_map[control] = edge.get('reason', 'yielded')
    return (
        dict(presses=in_presses, continued=in_continued, yielded=in_yielded),
        dict(presses=after_presses, continued=after_continued, yielded=after_yielded),
    )


def _continues_blocked_hold(drive, held_keys: tuple[str, ...]) -> bool:
    """An immediate identical hold produces no input edge or change of direction."""
    response = drive.on_stillness
    if drive.view != 'pan' or drive.turn_end_ms or drive.stillness_yaw or not held_keys:
        return False
    held = set(held_keys)
    if set(drive.keys) != held or response.controls_used() != held:
        return False
    duration = response.duration_ms
    return all(step.at_ms == 0 and step.count == 1 and step.duration_ms == duration
               for step in response.steps)


class Travel:
    """Count actual gaps only between successive movement requests. No synthetic presses."""

    def __init__(self):
        self.route_check = None
        self.aligning_landmark = False
        self.history = deque(maxlen=256)
        self.keys = frozenset()
        self.held_keys: tuple[str, ...] = ()
        self.policy = self.prior = None
        self.held_since = self.last_end = None
        self.waiting = self.stopped = self.resumed = False
        self.stops = 0
        self.interruptions = deque(maxlen=256)
        self._review_cursor = 0
        self._active_review_events: list[dict] = []
        self._reflex_edges: dict[int, list[dict]] = {}
        self._review_edge_cutoff: float = float('-inf')

    def record_reflex_edge(self, event: dict | None, kind: str, control: str, at: float, *,
                           reason: str | None = None) -> None:
        if event is None:
            return
        entry = dict(kind=kind, control=control, at=float(at))
        if reason is not None:
            entry['reason'] = reason
        self._reflex_edges.setdefault(id(event), []).append(entry)

    def activate(self, generation, drive, movement, now):
        self.route_check = None
        self.aligning_landmark = False
        keys = frozenset(drive.keys).intersection(movement)
        if drive.travel and not keys:
            # The Actor can identify travel even before directional bindings are learned.
            keys = frozenset(drive.keys)
        self.prior = self.policy if self.keys and keys else None
        self.policy = generation
        self.waiting = self.prior is not None and (self.held_since is not None or self.last_end is not None)
        if not self.waiting:
            self.last_end = None
        elif self.held_since is not None:
            self.last_end = now
        self.keys = keys
        self.held_keys = ()
        self.held_since = None
        self.stopped = self.resumed = False

    def reset(self):
        self.route_check = None
        self.aligning_landmark = False
        self.keys = frozenset()
        self.held_keys = ()
        self.held_since = self.last_end = None
        self.waiting = self.stopped = self.resumed = False

    def resume(self, now: float) -> bool:
        """Resume travel keys at most once per policy after an Actor-authored stillness detour finishes."""
        if not self.stopped or self.resumed or not self.keys:
            return False
        self.stopped = False
        self.resumed = True
        self.held_keys = ()
        self.held_since = None
        self.last_end = now
        return True

    def observe(self, down, now):
        held = tuple(sorted(self.keys.intersection(down)))
        if held:
            self.held_keys = held
            if self.held_since is None:
                if self.waiting:
                    self.history.append(dict(previous=self.prior, policy=self.policy,
                                             gap_ms=max(0, round((now-self.last_end)*1000))))
                    self.waiting = False
                self.held_since = now
                self.last_end = None
        elif self.held_since is not None:
            self.held_keys = ()
            self.held_since = None
            self.last_end = now
        else:
            self.held_keys = ()

    def take_review_updates(self, cutoff: float | None = None) -> list[dict]:
        """Return stillness events since the previous review, splitting reflex edges at capture cutoff."""
        prev_cutoff = self._review_edge_cutoff
        limit = float('inf') if cutoff is None else float(cutoff)
        if cutoff is not None:
            self._review_edge_cutoff = max(self._review_edge_cutoff, float(cutoff))
        candidates: list[dict] = []
        seen: set[int] = set()
        for ev in self._active_review_events:
            seen.add(id(ev))
            candidates.append(ev)
        new_count = max(0, self.stops - self._review_cursor)
        self._review_cursor = self.stops
        if new_count and self.interruptions:
            for ev in list(self.interruptions)[-min(new_count, len(self.interruptions)):]:
                if id(ev) not in seen:
                    seen.add(id(ev))
                    candidates.append(ev)
        updates: list[dict] = []
        still_active: list[dict] = []
        for ev in candidates:
            item = copy_stillness_event(ev)
            edges = self._reflex_edges.get(id(ev))
            has_after = False
            if edges is not None or ev.get('control') is not None:
                in_win, after_win = _partition_reflex_edges(edges or [], prev_cutoff, limit)
                item['reflex_edges_aligned'] = True
                item['interval_presses'] = in_win['presses']
                if in_win['continued']:
                    item['interval_continued'] = in_win['continued']
                if in_win['yielded']:
                    item['interval_yielded'] = in_win['yielded']
                if after_win['presses']:
                    item['after_capture_presses'] = after_win['presses']
                    has_after = True
                if after_win['continued']:
                    item['after_capture_continued'] = after_win['continued']
                    has_after = True
                if after_win['yielded']:
                    item['after_capture_yielded'] = after_win['yielded']
                    has_after = True
            updates.append(item)
            if ev.get('state') == 'active' or has_after:
                still_active.append(ev)
            else:
                self._reflex_edges.pop(id(ev), None)
        self._active_review_events = still_active
        return updates

    def on_stillness(self, drive, signal, turning_until, *, chunks, busy, now,
                     allow_sustained: bool = True) -> tuple[bool, bool]:
        """Stop movement on wall-collision stillness. Returns (stopped_now, started_reflex)."""
        # The optical-flow detector compares a full stationary interval. Only accept a
        # measurement made during this policy's uninterrupted motion, after any camera turn.
        sustained_move = bool(
            allow_sustained and self.keys
            and (drive.keys_ms is None or drive.keys_ms >= 900)
        )
        if (not self.stopped and (drive.travel or sustained_move) and not busy and signal.match.stuck
                and signal.match.generation == self.policy and self.held_since is not None
                and signal.captured >= max(self.held_since, turning_until)+STILLNESS_SECONDS):
            self.stops += 1
            self.stopped = True
            keys = list(self.held_keys) if self.held_keys else sorted(self.keys)
            event = dict(frame=signal.seq, policy=self.policy, keys=keys, state='stopped', presses={},
                         age_ms=round((now-signal.captured)*1000, 2),
                         held_ms=round((signal.captured-self.held_since)*1000))
            if getattr(signal.match, 'sector_flow_px', None) is not None:
                event['sector_flow_px'] = list(signal.match.sector_flow_px)
            previous = self.interruptions[-1] if self.interruptions else None
            # A first contact may slide past an edge under the planned hold.
            # Only suppress an identical retry after the preceding policy
            # already stopped on these keys and the new drive did not turn.
            repeated = bool(
                previous and self.prior is not None and previous['policy'] == self.prior
                and previous['keys'] == keys and not previous.get('yielded')
                and not previous.get('yaw') and previous['state'] in ('stopped', 'skipped_unchanged_hold')
            )
            self.interruptions.append(event)
            if response := drive.on_stillness:
                if not self.resumed:
                    if repeated and _continues_blocked_hold(drive, self.held_keys):
                        event['state'] = 'skipped_unchanged_hold'
                        return True, False
                    event.update(control=response.steps[0].control, state='active')
                    if chunks.trigger_reflex(response, 'stillness', now, cooldown_ms=0, event=event):
                        return True, True
                    event['state'] = 'not_started'
            return True, False
        return False, False


STILLNESS_SECONDS = .45
