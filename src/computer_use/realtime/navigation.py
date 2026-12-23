"""One bounded navigation timeline with a single, guarded, in-flight continuation."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from time import perf_counter
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from ..timed_input import Edge, compile_timeline, take_due_edge
from .capture import MAX_FRAME_AGE
from .policy import Box, Contract, Signal, Tuning

DIRECTIONS = frozenset('wasd')


class Continuation(Contract):
    """The initial decision fixes the scene, control set and total time budget."""
    anchor: Box
    controls: list[Literal['w', 'a', 's', 'd', 'space', 'move_relative']] = Field(min_length=1, max_length=6)
    max_ms: int = Field(ge=100)
    review_at_ms: int = Field(default=0, ge=0)
    threshold: float = Field(default=.91, ge=.78, le=1)

    @model_validator(mode='after')
    def validate_controls(self):
        if len(set(self.controls)) != len(self.controls) or not DIRECTIONS.intersection(self.controls):
            raise ValueError('Use distinct navigation controls including a direction.')
        if self.anchor.width * self.anchor.height > 1_200_000:
            raise ValueError('Use an anchor of at most 1.2 megapixels.')
        return self

    def segment(self, steps, *, offset=0, first_step=0):
        if not steps:
            raise ComputerUseError('Each navigation segment requires at least one step.')
        if any(s.get('action') not in ('hold_key', 'move_relative') for s in steps):
            raise ComputerUseError('Navigation supports only authorized movement keys, space and turns.')
        edges = compile_timeline(steps)
        if any((e.key or 'move_relative') not in self.controls for e in edges):
            raise ComputerUseError('Navigation segment requested a control outside the authorized set.')
        duration = edges[-1].at_ms
        if not any(e.key in DIRECTIONS and e.down and e.at_ms == 0 for e in edges):
            raise ComputerUseError('Each navigation segment must begin with movement at 0 ms.')
        if offset + duration > self.max_ms:
            raise ComputerUseError('Navigation exceeds max_ms.')
        if not offset:
            if self.review_at_ms >= duration or duration + 50 > self.max_ms:
                raise ComputerUseError('Allow time for visual review and at least one more movement step.')
            if not any(e.key in DIRECTIONS and not e.down and e.at_ms == duration for e in edges):
                raise ComputerUseError('Movement must reach the handoff boundary.')
        return [replace(e, at_ms=e.at_ms+offset, step=e.step+first_step) for e in edges]


class MotionDecision(Contract):
    kind: Literal['append', 'finish', 'stop']
    summary: str = Field(min_length=1, max_length=160)
    steps: list[dict] | None = Field(default=None, min_length=1)

    @model_validator(mode='after')
    def validate_choice(self):
        if (self.kind == 'append') != (self.steps is not None):
            raise ValueError('Only append requires steps.')
        return self


@dataclass(frozen=True)
class Proposal:
    kind: str
    edges: tuple[Edge, ...]
    seq: int
    summary: str
    model_ms: int


class NavigationScheduler:
    """Writer is the dispatch thread. The planner publishes a single immutable proposal."""

    def __init__(self, edges, device, inputs, origin, *, clock=perf_counter, review=True):
        self.device, self.inputs, self.origin, self.clock = device, inputs, origin, clock
        self.queue = deque(edges)
        self.step_end = {edge.step: edge.at_ms for edge in edges}
        self.boundary_ms = edges[-1].at_ms
        self.step_count = max(e.step for e in edges) + 1
        self.started: float | None = None
        self.first_down: float | None = None
        self.onset = None
        self.down: dict[str, int] = {}
        self.proposal: Proposal | None = None
        self.outcome = 'pending' if review else 'disabled'
        self.carried = []
        self.completed: set[int] = set()
        self.joined_steps: dict[int, int] = {}
        self.stop_reason = None
        self.conflicts = 0
        self.headroom = None
        self.dispatched = 0

    @property
    def next_deadline(self):
        if self.started is not None and self.queue:
            due = self.started + self.queue[0].at_ms/1000
            return min(due, self.boundary) if self.joined_steps else due
        return None

    @property
    def finished(self):
        return not self.queue and not self.down

    @property
    def held(self):
        return bool(self.down)

    @property
    def boundary(self):
        return self.started + self.boundary_ms/1000

    def offer(self, proposal: Proposal):
        """Called under the engine condition. Never extend a released or expired segment."""
        if self.started is None or self.proposal is not None:
            raise ComputerUseError('Only one navigation proposal is allowed.')
        self.proposal = proposal
        self.headroom = round((self.boundary-self.clock())*1000, 3)
        if self.stop_reason or self.finished or self.outcome != 'pending' or self.headroom <= 0:
            self.outcome = 'late'
        else:
            self.outcome = 'ready'

    def _apply(self):
        proposal = self.proposal
        self.outcome = proposal.kind
        if proposal.kind == 'stop':
            self.stop_reason = 'visual_stop'
            return
        if proposal.kind != 'append':
            return
        # Coalesce only direction keys at this explicit handoff. A jump/tap
        # always keeps its own up and down, as do ordinary timed sequences.
        ending = {e.key: e for e in self.queue if e.key in DIRECTIONS and not e.down
                  and e.at_ms == self.boundary_ms}
        starting = {e.key: e for e in proposal.edges if e.down and e.at_ms == self.boundary_ms}
        self.carried = sorted(ending.keys() & starting.keys())
        omit = set()
        for key in self.carried:
            before, after = ending[key], starting[key]
            self.joined_steps[before.step] = after.step
            omit.update((before, after))
        self.queue = deque(e for e in (*self.queue, *proposal.edges) if e not in omit)
        self.step_end.update((edge.step, edge.at_ms) for edge in proposal.edges)
        self.step_count = max(e.step for e in proposal.edges)+1

    def _record(self, edge, planned):
        now = self.clock()
        self.dispatched += 1
        self.inputs.dispatched(replace(edge, at_ms=round((planned-self.origin)*1000)),
                               round((now-self.origin)*1000), tuple(self.down))

    def release(self):
        failed = []
        for key, step in reversed(list(self.down.items())):
            try:
                self.device.reflex_edge(key, False)
                del self.down[key]
                self._record(Edge(0, step, key), self.clock())
            except Exception as exc:
                failed.append(f'{key}: {exc}')
        if failed:
            raise ComputerUseError('Failed to release navigation controls: ' + '; '.join(failed))

    def _stop(self, reason):
        self.stop_reason = reason
        self.release()

    def _reach_boundary(self, now: float):
        if now < self.boundary:
            return
        if self.outcome == 'pending':
            self.outcome = 'late'
        for key, step in list(self.down.items()):
            after = self.joined_steps.pop(step, None)
            if after is not None:
                self.completed.add(step)
                self.down[key] = after

    def tick(self, signal: Signal | None, revision: int, tuning: Tuning, cancelled):
        if self.stop_reason or self.finished:
            return
        now = self.clock()
        valid = (signal is not None and signal.revision == revision and not tuning.paused
                 and signal.streak >= tuning.confirmations and signal.captured <= signal.arrived <= now
                 and now-signal.captured <= MAX_FRAME_AGE)
        if cancelled():
            return self._stop('cancelled')
        if not valid or (self.started is not None and signal.since != self.onset):
            if self.started is not None:
                self._stop('scene_lost')
            return
        if self.started is None:
            self.started, self.onset = now, signal.since
        if self.outcome == 'ready':
            self._apply()
            if self.stop_reason:
                self.release()
                return
        self._reach_boundary(now)
        while self.queue:
            edge = self.queue[0]
            due = self.started + edge.at_ms/1000
            edge_now = self.clock()
            self._reach_boundary(edge_now)
            if edge_now < due:
                break
            if edge.key is None or edge.down:
                if edge.key is not None and not self.device.verify_reflex(edge.key, edge.area, 'none'):
                    self.conflicts += 1
                    return self._stop('control_conflict')
                if edge.key is None:
                    self.device.check()
                if cancelled():
                    return self._stop('stale_edge')
                frame_now = self.clock()
                self._reach_boundary(frame_now)
                if frame_now - signal.captured > MAX_FRAME_AGE:
                    return self._stop('stale_edge')
                due_now = self.clock()
                self._reach_boundary(due_now)
                if due_now - due > MAX_FRAME_AGE:
                    return self._stop('stale_edge')
            dispatch_now = self.clock()
            edge = take_due_edge(self.queue, (dispatch_now-self.started)*1000)
            if edge.key is None:
                self.device.relative(edge.dx, edge.dy)
            else:
                self.device.reflex_edge(edge.key, edge.down)
                if edge.down:
                    self.down[edge.key] = edge.step
                    if self.first_down is None and edge.key in DIRECTIONS:
                        self.first_down = self.clock()
                else:
                    del self.down[edge.key]
            if edge.at_ms + edge.span_ms == self.step_end[edge.step]:
                self.completed.add(edge.step)
            self._record(edge, due)
            self._reach_boundary(dispatch_now)

    def stats(self):
        return dict(held=self.held, conflicts=self.conflicts, continuation=self.outcome,
                    boundary_ms=self.boundary_ms, headroom_ms=self.headroom, carried=self.carried,
                    completed_steps=len(self.completed), total_steps=self.step_count, edges=self.dispatched,
                    decision=self.proposal.summary if self.proposal else None,
                    model_ms=self.proposal.model_ms if self.proposal else None,
                    decision_frame=self.proposal.seq if self.proposal else None)
