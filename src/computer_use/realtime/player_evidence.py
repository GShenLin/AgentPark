"""Frame-aligned co-play evidence, derived only from the verified game control journal."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from threading import Lock


@dataclass(frozen=True)
class Span:
    control: str
    start: int
    end: int | None
    transferred: bool = False
    delta: tuple[int, int] | None = None

    def project(self, start, until):
        lower = max(start, self.start)
        upper = min(until, self.end) if self.end is not None else until
        return dict(control=self.control, at_ms=lower, duration_ms=upper-lower,
                    continued=self.start < start, held=self.end is None or self.end > until)


class _Timeline:
    """Only already accepted control transitions, without coordinates, text or raw virtual keys."""

    def __init__(self, source):
        self.source = source
        self.lock = Lock()
        self.held = {}
        self.finished: deque[Span] = deque(maxlen=2048)
        self.through = -1
        self.gaps = deque(maxlen=128)
        self.evicted_until = -1

    def _gap(self, at, *, since=None):
        if len(self.gaps) == self.gaps.maxlen:
            self.evicted_until = max(self.evicted_until, self.gaps[0][1])
        self.gaps.append((at if since is None else since, at))

    def _finish(self, span):
        if len(self.finished) == self.finished.maxlen:
            self.evicted_until = max(self.evicted_until, self.finished[0].end)
        self.finished.append(span)

    def window(self, start: int, end: int, *, limit=16):
        return self.read(start, end, limit=limit)[0]

    def read(self, start: int, end: int, *, limit=16):
        with self.lock:
            until = min(end, self.through)
            incomplete = self.evicted_until >= start or any(
                start <= last and first <= until for first, last in self.gaps)
            spans = list(self.held.values())
            for span in reversed(self.finished):
                if span.end < start:
                    break
                if span.start <= until:
                    spans.append(span)
        if until < start:
            return None, until
        visible = [s for s in spans if s.start <= until]
        if not visible and not incomplete:
            return None, until
        motion = [s for s in visible if s.control == 'move_relative']
        actions = sorted((s for s in visible if s.control != 'move_relative'), key=lambda s: s.start)
        result = dict(source=self.source, from_ms=start, through_ms=until, frame_ms=end,
                      incomplete=incomplete or len(actions) > limit,
                      omitted=max(0, len(actions)-limit),
                      actions=[s.project(start, until) for s in actions[-limit:]])
        transfers = [[s.control, s.end] for s in actions[-limit:] if s.transferred and s.end <= until]
        if transfers:
            result['transferred_to_player_ms'] = transfers
        if motion:
            result['pointer_motion_ms'] = [min(s.start for s in motion), max(s.start for s in motion)]
            if self.source == 'agent':
                result['relative_counts'] = [sum(s.delta[axis] for s in motion) for axis in (0, 1)]
        return result, until


class ActorTimeline(_Timeline):
    """Append on the sole drive writer. Transfers end ownership without synthesizing key-up."""

    def __init__(self):
        super().__init__('agent')

    def record(self, ms, key, down, *, transferred=False, dx=0, dy=0):
        with self.lock:
            if not key:
                self._finish(Span('move_relative', ms, ms, delta=(dx, dy)))
            elif down:
                self.held[key] = Span(key, ms, None)
            else:
                self._finish(replace(self.held.pop(key), end=ms, transferred=transferred))

    def at_frame(self, start, frame_ms):
        with self.lock:
            self.through = frame_ms
        return self.window(start, frame_ms, limit=96)


class PlayerTimeline(_Timeline):
    """Accept only game controls already scoped by the verified physical journal."""

    def __init__(self, controls):
        super().__init__('player')
        self.controls = frozenset(controls)

    def sample(self, player: dict, stamp: int):
        with self.lock:
            first, self.through = self.through+1, stamp
            if player.get('truncated') or not player['available']:
                # A frame inside a failed probe interval also lacks evidence.
                self._gap(stamp, since=min(first, stamp))
                self.held.clear()
                return
            for edge in player['events']:
                if edge['source'] != 'player':
                    continue
                key, at = edge['control'], edge['at_ms']
                if key == 'mouse_move':
                    if 'move_relative' in self.controls:
                        self._finish(Span('move_relative', at, at))
                    continue
                control = key.removesuffix('_l').removesuffix('_r')
                if control not in self.controls:
                    self._gap(at)
                    continue
                if edge['down']:
                    self.held[key] = Span(control, at, None)
                elif key in self.held:
                    self._finish(replace(self.held.pop(key), end=at))
                else:
                    self._gap(at)


def compact_actions(data):
    """Keep exact timings in prompts with the schema given once for the entire window."""
    result = dict(data)
    result['columns'] = ['control', 'at_ms', 'duration_ms', 'continued', 'held']
    result['actions'] = [[a[key] for key in result['columns']] for a in data['actions']]
    return result


def trim_actions(data, first):
    """Restrict a retained observation to the start of a disjoint incident."""
    if not data or first > data['through_ms']:
        return None
    if first <= data['from_ms']:
        return data
    actions = []
    for item in data['actions']:
        at = item['at_ms']
        end = at + item['duration_ms']
        if end >= first:
            actions.append(dict(item, at_ms=max(at, first), duration_ms=end-max(at, first),
                                continued=item['continued'] or at < first))
    trimmed = dict(data, actions=actions, from_ms=first)
    motion = trimmed.pop('pointer_motion_ms', None)
    if motion and motion[1] >= first:
        trimmed['pointer_motion_ms'] = motion if motion[0] >= first else [motion[1], motion[1]]
        trimmed['incomplete'] |= motion[0] < first
    return trimmed if actions or 'pointer_motion_ms' in trimmed or trimmed['incomplete'] else None
