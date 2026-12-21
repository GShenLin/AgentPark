"""One bounded input journal per action, sharing the session's existing monitor."""
from __future__ import annotations

from contextlib import contextmanager
import threading
import time
from typing import TYPE_CHECKING

from .desktop_surface import is_desktop_target
from .human_guard import Win32LowLevelInputMonitor
from .player_controls import PlayerControls
from .timed_input import Edge

if TYPE_CHECKING:
    from .realtime.player_evidence import PlayerTimeline


class ActionInputs:
    """One sampling consumer; never hold the dispatch lock over a focus probe or capture."""

    def __init__(self, window: dict, monitor: Win32LowLevelInputMonitor | None, *, verified_root=None):
        self.window_id = window['id']
        self.monitor = monitor
        self.player = (
            PlayerControls(window, verified_root=verified_root)
            if (monitor is not None and not is_desktop_target(window)) else None
        )
        self.player_trace: PlayerTimeline | None = None
        self.changed = threading.Event()
        self._lock = threading.Lock()
        self._agent: list[dict] = []
        self._held: tuple[str, ...] = ()
        self._events: list[dict] = []
        self._player_events = 0
        self._truncated = False
        self.origin: float = time.perf_counter()

    def _physical(self, vk: int, down: bool, now: float, point: tuple[int, int] | None) -> None:
        if self.player is not None and self.player.on_control(vk, down, now, point):
            self.changed.set()

    @contextmanager
    def recording(self):
        if self.monitor is not None and self.monitor.player_edge is not None:
            raise RuntimeError('Input monitor already has a receiver.')
        try:
            if self.player is not None:
                self.player.arm()
            # Use QPC throughout playback, WGC, hook events and capture. On Windows
            # Python 3.12 monotonic() advances in ~15.6 ms steps and has a different epoch.
            self.origin = time.perf_counter()
            if self.monitor is not None:
                self.monitor.player_edge = self._physical
            yield self
        finally:
            if self.monitor is not None:
                self.monitor.player_edge = None
            if self.player is not None:
                self.player.close()

    def completed(self, action: str, step: int) -> None:
        # Record completed UI operations, not their payloads (text, values or key chords).
        if action != 'wait':
            self._agent.append(dict(source='agent', control=action, step=step,
                                    at_ms=round((time.perf_counter() - self.origin) * 1000)))

    def dispatched(self, edge: Edge, at_ms: int, held: tuple[str, ...]) -> None:
        info = dict(source='agent', at_ms=at_ms, planned_ms=edge.at_ms, step=edge.step)
        if edge.key is None:
            info.update(control='move_relative', dx=edge.dx, dy=edge.dy)
            if edge.coalesced:
                info.update(segments=1, coalesced=edge.coalesced, end_ms=at_ms,
                            planned_end_ms=edge.at_ms+edge.span_ms)
        else:
            info.update(control=edge.key, down=edge.down)
        with self._lock:
            # Keep one motion span per step and sample. Never fold a button/key edge into it.
            previous = self._agent[-1] if self._agent else None
            if (edge.key is None and previous and previous['control'] == 'move_relative'
                    and previous['step'] == edge.step):
                previous['dx'] += edge.dx
                previous['dy'] += edge.dy
                previous['end_ms'] = at_ms
                previous['planned_end_ms'] = edge.at_ms+edge.span_ms
                previous['segments'] = previous.get('segments', 1) + 1
                if edge.coalesced:
                    previous['coalesced'] = previous.get('coalesced', 0) + edge.coalesced
            else:
                self._agent.append(info)
            self._held = held
            self.changed.set()

    def relinquish(self, held: tuple[str, ...]) -> None:
        """A human physically holds an overlapping control. No synthetic key-up was sent."""
        with self._lock:
            self._held = held
            self.changed.set()

    def snapshot(self, *, live=False) -> tuple[float, dict]:
        sample = None

        def cutoff():
            nonlocal sample
            with self._lock:
                self.changed.clear()
                sample = time.perf_counter(), self._agent, list(self._held)
                self._agent = []
            return sample[0]

        if self.player is None:
            player = dict(available=False, reason='monitor_unavailable', held=[], events=[])
        else:
            player = self.player.snapshot(self.origin, cutoff if live else cutoff())
        if sample is None:  # Unavailable focus does not discard agent edges.
            cutoff()
        stamp, agent, held = sample
        if self.player_trace is not None:
            self.player_trace.sample(player, round((stamp-self.origin)*1000))
        events = sorted([*agent, *player['events']], key=lambda event: event['at_ms'])
        # Bound returned metadata independently of JPEG eviction. Keep all agent edges.
        for event in events:
            if event['source'] == 'player':
                if self._player_events >= 128:
                    self._truncated = True
                    continue
                self._player_events += 1
            self._events.append(event)
        self._truncated |= player.get('truncated', False)
        controls = dict(window_id=self.window_id, at_ms=round((stamp - self.origin) * 1000),
                        held=dict(agent=held, player=player['held']), events=events,
                        player_available=player['available'])
        if not player['available']:
            controls['player_reason'] = player['reason']
        if player.get('truncated'):
            controls['truncated'] = True
        return stamp, controls

    def receipt(self) -> dict:
        _, controls = self.snapshot()
        return dict(input_events=sorted(self._events, key=lambda e: e['at_ms']),
                    input_events_truncated=self._truncated, controls=controls)
