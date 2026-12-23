"""Per-policy dispatch evidence. The short raw edge ring may roll over many times during play."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .visual_events import ConfirmedStateChange

MAX_POLICY_TIMING_CHANGES = 8


@dataclass
class PolicyTiming:
    """Causal timing ledger linking observation, confirmed state changes, activation, and first press."""

    policy: int
    source_frame: int | None
    observed_ms: int | None
    activated_frame: int
    activated_ms: int
    chunk_requires_unchanged: bool = False
    chunk_prompt_control: str | None = None
    chunk_controls: tuple[str, ...] = ()
    chunk_outcome: str | None = None
    skipped_chunk: dict | None = None
    prompt_gate: dict | None = None
    first_press_ms: int | None = None
    first_press_control: str | None = None
    first_press_origin: str | None = None
    first_press_by_control: dict[str, int] = field(default_factory=dict)
    first_chunk_press_ms: int | None = None
    first_chunk_press_control: str | None = None
    prior_reflex_presses: dict[str, int] = field(default_factory=dict)
    confirmed_changes: list[dict] = field(default_factory=list)
    confirmed_change_count: int = 0
    _changed_before_activation: bool = field(default=False, repr=False)
    _changed_before_first_press: bool = field(default=False, repr=False)
    _changed_before_chunk_press: bool = field(default=False, repr=False)
    _seen_changes: set[tuple] = field(default_factory=set, repr=False)

    def record_change(self, change: ConfirmedStateChange, *, at_activation: bool = False) -> bool:
        """Record a confirmed state change strictly after source_frame using real scheduler visibility order."""
        if self.source_frame is None or self.source_frame < 0 or change.frame <= self.source_frame:
            return False
        key = (change.kind, change.frame, change.onset_frame, change.confirmed_ms)
        if key in self._seen_changes:
            return False
        self._seen_changes.add(key)
        self.confirmed_change_count += 1
        if at_activation:
            phase = 'before_activation'
        elif self.first_press_ms is None:
            phase = 'before_first_press'
        else:
            phase = 'after_first_press'
        known_before_chunk = at_activation or self.first_chunk_press_ms is None
        row = {**change.to_dict(), 'phase': phase}
        if len(self.confirmed_changes) < MAX_POLICY_TIMING_CHANGES:
            self.confirmed_changes.append(row)
        else:
            self.confirmed_changes = [self.confirmed_changes[0], *self.confirmed_changes[2:], row]
        if phase == 'before_activation':
            self._changed_before_activation = True
        if phase in ('before_activation', 'before_first_press'):
            self._changed_before_first_press = True
        if known_before_chunk:
            self._changed_before_chunk_press = True
        return True

    def record_press(self, ms: int, key: str, origin: str | None, *,
                     reflex_policy: int | None = None, is_base_chunk: bool = False) -> None:
        """Attribute a physical press to this policy or separately to a carried-over prior-policy reflex."""
        if reflex_policy is not None and reflex_policy != self.policy:
            self.prior_reflex_presses[key] = self.prior_reflex_presses.get(key, 0) + 1
            return
        if self.first_press_ms is None:
            self.first_press_ms = ms
            self.first_press_control = key
            self.first_press_origin = origin
        self.first_press_by_control.setdefault(key, ms)
        if is_base_chunk:
            if self.first_chunk_press_ms is None:
                self.first_chunk_press_ms = ms
                self.first_chunk_press_control = key
            self.chunk_outcome = 'started'

    def record_prompt_gate(self, details: dict) -> None:
        """Record the latest auditable prompt-gate verification snapshot for this policy."""
        self.prompt_gate = dict(details)

    def mark_chunk_outcome(self, state: str, *, change: ConfirmedStateChange | None = None,
                           prompt_details: dict | None = None) -> None:
        self.chunk_outcome = state
        if state == 'skipped_state_changed' and change is not None:
            self.skipped_chunk = {**change.to_dict(), 'controls': list(self.chunk_controls)}
        elif state in ('skipped_prompt_absent', 'skipped_prompt_changed') and prompt_details is not None:
            self.skipped_chunk = {**prompt_details, 'controls': list(self.chunk_controls)}

    def snapshot(self) -> dict:
        snap: dict = dict(
            policy=self.policy,
            source_frame=self.source_frame,
            observed_ms=self.observed_ms,
            activated_frame=self.activated_frame,
            activated_ms=self.activated_ms,
        )
        if self.observed_ms is not None:
            snap['observed_to_activated_ms'] = self.activated_ms - self.observed_ms
        if self.first_press_ms is not None:
            snap['first_press_ms'] = self.first_press_ms
            snap['first_press_control'] = self.first_press_control
            if self.first_press_origin is not None:
                snap['first_press_origin'] = self.first_press_origin
            snap['activated_to_first_press_ms'] = self.first_press_ms - self.activated_ms
            if self.observed_ms is not None:
                snap['observed_to_first_press_ms'] = self.first_press_ms - self.observed_ms
        if self.first_press_by_control:
            snap['first_press_by_control'] = dict(self.first_press_by_control)
        if self.chunk_controls:
            snap['chunk_controls'] = list(self.chunk_controls)
            snap['chunk_requires_unchanged'] = self.chunk_requires_unchanged
            if self.chunk_prompt_control is not None:
                snap['chunk_prompt_control'] = self.chunk_prompt_control
        if self.chunk_outcome is not None:
            snap['chunk_outcome'] = self.chunk_outcome
        if self.prompt_gate is not None:
            snap['prompt_gate'] = dict(self.prompt_gate)
        if self.first_chunk_press_ms is not None:
            snap['first_chunk_press_ms'] = self.first_chunk_press_ms
            snap['first_chunk_press_control'] = self.first_chunk_press_control
            snap['activated_to_chunk_press_ms'] = self.first_chunk_press_ms - self.activated_ms
            if self.observed_ms is not None:
                snap['observed_to_chunk_press_ms'] = self.first_chunk_press_ms - self.observed_ms
        if self.skipped_chunk is not None:
            snap['skipped_chunk'] = dict(self.skipped_chunk)
        if self.prior_reflex_presses:
            snap['prior_reflex_presses'] = dict(self.prior_reflex_presses)
        if self.confirmed_changes:
            snap['confirmed_changes'] = [dict(row) for row in self.confirmed_changes]
            snap['confirmed_change_count'] = self.confirmed_change_count
            snap['changed_before_activation'] = self._changed_before_activation
            snap['changed_before_first_press'] = self._changed_before_first_press
            if self.first_chunk_press_ms is not None:
                snap['changed_before_chunk_press'] = self._changed_before_chunk_press
        return snap


@dataclass
class DispatchReceipt:
    generation: int
    capture_ms: int | None
    activated_ms: int | None = None
    inherited: tuple[str, ...] = ()
    first_edge_ms: int | None = None
    first_press_ms: dict[str, int] = field(default_factory=dict)
    presses: Counter = field(default_factory=Counter)
    withheld: Counter = field(default_factory=Counter)
    transferred: Counter = field(default_factory=Counter)
    pointer_events: int = 0
    timing: PolicyTiming | None = None

    def activate(self, ms, held):
        if self.activated_ms is not None:
            raise ValueError('A published drive cannot become active twice.')
        if self.capture_ms is not None and ms < self.capture_ms:
            raise ValueError('Policy activation predates its observation.')
        self.activated_ms = ms
        self.inherited = tuple(sorted(held))

    def record(self, ms, key, down, dx, dy, transferred):
        if transferred:
            self.transferred[key] += 1
            return
        if not (down or dx or dy):
            return
        if self.first_edge_ms is None:
            self.first_edge_ms = ms
        if down:
            self.first_press_ms.setdefault(key, ms)
            self.presses[key] += 1
        if dx or dy:
            self.pointer_events += 1

    def activation_context(self, player_actions):
        if self.capture_ms is None or self.activated_ms is None:
            return None
        status = dict(policy=self.generation, source_view_ms=self.capture_ms, activated_ms=self.activated_ms)
        if self.inherited:
            status['already_held_by_actor'] = self.inherited
        if player_actions:
            start, end = self.capture_ms, self.activated_ms
            presses = Counter(e['control'] for e in player_actions['actions']
                              if not e['continued'] and start < e['at_ms'] < end)
            status['player_presses_before_activation'] = dict(presses)
            status['partial'] = (player_actions['incomplete'] or player_actions['from_ms'] > start+1
                                 or player_actions['through_ms'] < end)
        return status

    def report(self):
        controls = set(self.presses)
        if self.pointer_events:
            controls.add('move_relative')
        dispatch = dict(observed_ms=self.capture_ms, activated_ms=self.activated_ms,
                        inherited=self.inherited, presses=dict(self.presses),
                        first_press_ms=dict(self.first_press_ms), pointer_events=self.pointer_events,
                        withheld=dict(self.withheld), transferred=dict(self.transferred))
        if self.timing is not None:
            dispatch['timing'] = self.timing.snapshot()
        return dict(observed_controls=sorted(controls), first_edge_ms=self.first_edge_ms, dispatch=dispatch)
