"""Bounded input timelines. All timestamps use the same monotonic origin as the samples."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import time
from typing import Callable, Protocol

from src.runtime_cancellation import raise_if_cancel_requested
from .contracts import ComputerUseError, integer
from .realtime.contracts import Box


TIMED_ACTIONS = ('hold_key', 'move_relative', 'hold_mouse')
TIMED_FIELDS = {
    'at_ms': {'type': 'integer', 'minimum': 0},
    'duration_ms': {'type': 'integer', 'minimum': 50},
    'dx': {'type': 'integer', 'minimum': -2400, 'maximum': 2400},
    'dy': {'type': 'integer', 'minimum': -2400, 'maximum': 2400},
}
TIMED_HELP = ('For foreground timed input use a separate batch of hold_key(key,duration_ms), '
              'move_relative(dx,dy,duration_ms for sustained steering), hold_mouse(mouse_button,duration_ms,area) only. '
              'hold_mouse pulses the current cursor on verified gameplay surfaces only (at least 50ms, '
              'area = verified gameplay rectangle x,y,width,height in image pixels containing pointer_image, '
              'NOT a target box). For simultaneous play put hold_key and move_relative at 0 with the same '
              'duration_ms, and schedule hold_mouse during that interval. Chain turns at adjoining offsets '
              'for longer pans. Use include_history=false for final-only feedback. Never use click or press_key '
              'with timing fields. Use ascending at_ms offsets (default 0), overlapping different '
              'keys allowed. Single keys: a-z, 0-9, space, arrows, shift, ctrl. '
              'Historical samples show dispatched inputs, not verified outcomes. Only fresh IDs authorize input. ')
HOLD_KEYS = tuple('abcdefghijklmnopqrstuvwxyz0123456789') + (
    'space', 'left', 'right', 'up', 'down', 'shift', 'ctrl',
)


class InputDevice(Protocol):
    def check(self) -> None: ...
    def key(self, key: str, down: bool) -> None: ...
    def relative(self, dx: int, dy: int) -> None: ...
    def mouse(self, control: str, down: bool, area: Box) -> None: ...


@dataclass(frozen=True)
class Edge:
    at_ms: int
    step: int
    key: str | None
    down: bool = False
    dx: int = 0
    dy: int = 0
    area: Box | None = None
    # Only a combined turn spans more than one scheduled point. Relative
    # duration survives navigation's translation into the session clock.
    span_ms: int = 0
    coalesced: int = 0


def _turn(step: dict, at: int, idx: int, available: int | None, movement_ms: int) -> list[Edge]:
    """Sample a linear turn at up to 125 Hz. Round cumulative positions, not individual deltas."""
    dx, dy = (integer(step[k], k, -2400, 2400) for k in ('dx', 'dy'))
    if not dx and not dy:
        raise ComputerUseError('Relative movement cannot be zero.')
    distance = max(abs(dx), abs(dy))
    if 'duration_ms' in step:
        duration = integer(step['duration_ms'], 'duration_ms', 50)
    elif distance <= 40:
        return [Edge(at, idx, None, dx=dx, dy=dy)]
    else:
        # Smooth 125Hz camera turn (~2000 counts/sec default, or matched to simultaneous WASD hold).
        duration = movement_ms or max(50, round(0.5 * distance))
        if available is not None:
            duration = min(available, duration)
        if duration < 16:
            raise ComputerUseError('Allow at least 16 ms between camera turns.')
    if available is not None and duration > available:
        raise ComputerUseError('Overlapping relative movements are not allowed.')
    count = min(distance, max(1, round(duration / 8)))
    x = y = 0
    edges = []
    for i in range(1, count + 1):
        nx, ny = round(dx*i/count), round(dy*i/count)
        edges.append(Edge(at + round(duration*i/count), idx, None, dx=nx-x, dy=ny-y))
        x, y = nx, ny
    return edges


def compile_timeline(steps: list[dict], *, image_size: tuple[int, int] | None = None) -> list[Edge]:
    """Each hold owns its release; release edges precede new presses at a shared boundary."""
    edges = []
    ends = {}
    # Resolve simultaneous movement and adjacent turns in one pass, regardless
    # of whether the movement or turn was listed first at a shared timestamp.
    movement_ms = {}
    turns = []
    previous = 0
    for idx, step in enumerate(steps):
        action = step.get('action')
        at = integer(step.get('at_ms', 0), 'at_ms', previous)
        previous = at
        if action not in TIMED_ACTIONS:
            raise ComputerUseError('Use only hold_key, hold_mouse or move_relative in a timed batch. '
                                   'For an authorized game button use hold_mouse with the verified viewport, '
                                   'not a UI click. No input dispatched.')
        fields = set(step) - {'action', 'at_ms'}
        area = None
        if action == 'hold_key' and fields == {'key', 'duration_ms'}:
            key = step['key']
            if not isinstance(key, str) or key.lower() not in HOLD_KEYS:
                raise ComputerUseError('hold_key requires one supported key per step.')
            key = key.lower()
        elif action == 'hold_mouse' and fields in ({'mouse_button', 'duration_ms', 'area'}, {'mouse_button', 'duration_ms'}):
            if step['mouse_button'] not in ('left', 'right') or image_size is None:
                raise ComputerUseError('hold_mouse requires a left/right button and screenshot dimensions.')
            if 'area' in step:
                try:
                    area = Box.model_validate(step['area'])
                except ValueError as exc:
                    raise ComputerUseError('Invalid hold_mouse area; expected x,y,width,height in image pixels.') from exc
            else:
                area = Box(x=0, y=0, width=image_size[0], height=image_size[1])
            if area.x + area.width > image_size[0] or area.y + area.height > image_size[1]:
                raise ComputerUseError(f'hold_mouse area exceeds {image_size[0]}x{image_size[1]} image pixels.')
            key = 'mouse_' + step['mouse_button']
        elif action == 'move_relative' and fields in ({'dx', 'dy'}, {'dx', 'dy', 'duration_ms'}):
            turns.append((idx, at))
            continue
        else:
            raise ComputerUseError('Use only hold_key, hold_mouse or move_relative with their exact fields.')
        duration = integer(step['duration_ms'], 'duration_ms', 50)
        end = at + duration
        if key in ('w', 'a', 's', 'd'):
            movement_ms[at] = max(movement_ms.get(at, 0), duration)
        if ends.get(key, 0) > at:
            raise ComputerUseError('Overlapping holds of the same control are not allowed.')
        ends[key] = end
        edges.extend((Edge(at, idx, key, True, area=area), Edge(end, idx, key, area=area)))
    if 'ctrl' in ends and any(edge.area for edge in edges):
        raise ComputerUseError('Do not combine Ctrl and timed mouse input.')
    for i, (idx, at) in enumerate(turns):
        available = turns[i+1][1] - at if i+1 < len(turns) else None
        edges.extend(_turn(steps[idx], at, idx, available, movement_ms.get(at, 0)))
    return sorted(edges, key=lambda e: (e.at_ms, e.down or e.key is None, e.step))


def take_due_edge(queue: deque[Edge], elapsed_ms: float) -> Edge:
    """Catch up a delayed turn once, preserving its displacement and the first edge's deadline."""
    edge = queue.popleft()
    if edge.key is not None:
        return edge
    dx, dy = edge.dx, edge.dy
    last_ms, skipped = edge.at_ms, 0
    while queue and queue[0].key is None and queue[0].step == edge.step and queue[0].at_ms <= elapsed_ms:
        next_edge = queue.popleft()
        dx += next_edge.dx
        dy += next_edge.dy
        last_ms = next_edge.at_ms
        skipped += 1
    if not skipped:
        return edge
    return replace(edge, dx=dx, dy=dy, span_ms=last_ms-edge.at_ms, coalesced=skipped)


def play(edges: list[Edge], device: InputDevice, cancel, origin: float, record: Callable,
         *, clock=time.perf_counter, sleep=time.sleep) -> None:
    held: dict[str, Box | None] = {}

    def dispatch(key, down, area):
        if area is not None:
            device.mouse(key, down, area)
        else:
            device.key(key, down)
    try:
        pending = deque(edges)
        while pending:
            edge = pending[0]
            deadline = origin + edge.at_ms / 1000
            while True:
                raise_if_cancel_requested(cancel)
                device.check()
                raise_if_cancel_requested(cancel)
                remaining = deadline - clock()
                if remaining <= 0:
                    break
                sleep(min(.01, remaining))
            if edge.key is None or edge.down:
                if clock() - deadline > .1:
                    raise ComputerUseError('Input deadline missed; refusing to dispatch a stale action.')
            edge = take_due_edge(pending, (clock()-origin)*1000)
            if edge.key is None:
                device.relative(edge.dx, edge.dy)
            else:
                dispatch(edge.key, edge.down, edge.area)
                if edge.down:
                    held[edge.key] = edge.area
                else:
                    del held[edge.key]
            record(edge, round((clock() - origin) * 1000), tuple(held))
    finally:
        # Do not check foreground/cancellation on release: even a lost window must not latch keys.
        failed = []
        for key in reversed(held):
            try:
                dispatch(key, False, held[key])
            except Exception as exc:
                failed.append(f'{key}: {exc}')
        if failed:
            raise ComputerUseError('Failed to release keys: ' + '; '.join(failed))
