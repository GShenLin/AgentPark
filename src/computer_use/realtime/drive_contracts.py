"""Contracts for continuous 125Hz live gameplay control."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, PrivateAttr, model_validator

from ..contracts import ComputerUseError
from .directions import Directions, STANDARD, validation_directions
from .action_space import ActionChunk, LiveDispatchControl, LiveMouseButton
from .bar_state import BarReading
from .color_cues import ColorCue, CueEdge
from .gauge import GaugeReading, GaugeTrigger, NoDepletionResponse
from .icon_watch import IconHit, IconWatch
from .motion_evidence import MovementSample
from .pan_path import PanStep, validate_turns
from .policy import Box, Contract, Match
from .prompt_gate import ChunkPrompt, PromptGateReading

# Limit frame age for new device edges and captured observations independently.
LIVE_EDGE_MAX_AGE = 0.180
LIVE_FRAME_GAP_TOLERANCE = 0.350
TRACKING_LOSS_TIMEOUT = 0.35
NAV_TRACKING_LOSS_TIMEOUT = 0.85
# Stationary search uses brisk ~90 deg Step-and-Hold (~0.71s per step, full 360 in 4 steps)
# so the camera scans rapidly without spinning past a spotted target during visual review.
SEARCH_SWEEP_RATE = 2800.0
SEARCH_STEP_COUNTS = 2000.0
MAX_SEARCH_YAW_RATE = 3600.0
MAX_POLICY_PITCH_COUNTS = 160.0
MAX_TRACK_RUNAWAY_COUNTS = 1600.0
MAX_TRAVEL_TRACK_YAW_COUNTS = 700.0
FACING_ALIGN_HOLD_SEC = 0.34
FACING_YAW_THRESHOLD = 150.0


class WatchTrigger(Contract):
    """60fps local visual-change reflex inside a viewport region (e.g. bobber bite, QTE zone, prompt)."""

    region: Box
    control: LiveDispatchControl
    hold_ms: int = Field(default=80, ge=30, le=500)
    settle_ms: int = Field(default=600, ge=0, le=5000)
    threshold: float = Field(default=0.12, ge=0.03, le=0.60)


class Drive(Contract):
    _movement: frozenset[str] = PrivateAttr(default=STANDARD.keys)
    view: Literal['search', 'track', 'pan'] = Field(
        description='search=sweep for target (omit target); track=lock onto visible target (MUST provide target box); pan=fixed or manual yaw/pitch (omit target).',
    )
    keys: list[LiveDispatchControl]
    travel: bool = Field(default=False, description=(
        'For continuous traversal, set true with movement keys. Review in motion, carry across inference, '
        'release these keys on detected standstill. Omit keys_ms unless an explicit stop is intended.'))
    on_stillness: ActionChunk | None = Field(default=None, description=(
        'With travel=true, one finite response you choose if motion stops unexpectedly after the turn. '
        'Starts in place of the travel keys, once, while this policy is current. No automatic retry.'))
    stillness_yaw: int = Field(default=0, ge=-4000, le=4000, description=(
        'With travel=true, optional 450ms camera turn rate (+right, -left) triggered once on stillness '
        'so the avatar faces away from the wall before the next visual review.'))
    stillness_resume: bool = Field(default=False, description=(
        'With travel=true and on_stillness/stillness_yaw, resume travel keys once after the brief detour '
        'and camera turn complete (while the refreshed review runs) so navigation stays fluid without a 9s pause.'))
    keys_ms: int | None = Field(default=None, ge=30,
        description='Exact release deadline for precision or a short tap. Omit to hold through the next review.')
    review_ms: int | None = Field(default=None, ge=0,
        description='Observe while moving at this offset. Omit for settled feedback.')
    target: Box | None = Field(
        default=None,
        description='REQUIRED when view="track" (visible box x,y,width,height >=12x12 inside viewport); MUST be omitted when view="pan" or "search".',
    )
    yaw: int = Field(default=0, ge=-4000, le=4000)
    aim_x: int | None = Field(
        default=None, ge=0,
        description='Viewport X pixel (0..width) to center horizontally using calibrated camera pan. Prefer over raw yaw for visible paths/openings; omit yaw/turn_deg/turns.',
    )
    turn_deg: int | None = Field(
        default=None, ge=-180, le=180,
        description='Calibrated horizontal turn angle in degrees (+right, -left) for off-screen turns (e.g. -90 left, +120 right). Omit yaw/aim_x/turns.',
    )
    pan_ms: int = Field(default=450, ge=40, le=3000,
                        description='Duration of a manual pan, independent of model latency.')
    pitch: int = Field(default=0, ge=-4000, le=4000)
    pitch_enabled: bool = False
    turns: list[PanStep] = Field(default_factory=list, description=(
        'Timed additional pans. Each at_ms is relative to drive start. Use non-overlapping segments '
        'in time order. Rates are counts per second. Works alongside a movement chunk.'))
    button: LiveMouseButton | None = None
    hold_ms: int = Field(default=70, ge=50)
    interval_ms: int = Field(default=300, ge=50)
    chunk: ActionChunk | None = Field(default=None, description=(
        'A fresh chunk starts at its first free input tick. A reaction can delay this clock. '
        'Camera turns, review_ms and keys_ms still use the drive start.'))
    chunk_wait_ms: int | None = Field(default=None, ge=0, description=(
        'If input is occupied, discard this unstarted chunk after this much delay. '
        'Zero requires immediate availability. Omit to allow waiting until superseded.'))
    chunk_requires_unchanged: bool = Field(default=False, description=(
        'Set true ONLY for a finite one-shot chunk (repeat=false) that depends on the observed scene state '
        'remaining unchanged. Skips only this unstarted chunk if a confirmed meter drop or status change '
        'occurs after capture before its first press, keeping keys, camera, and local reactions active.'))
    chunk_prompt: ChunkPrompt | None = Field(default=None, description=(
        'Set ONLY for a finite one-shot chunk (repeat=false) that depends on a currently visible framed '
        'single-key prompt. Fresh perception frames verify the prompt is still present before the chunk '
        'starts and skip only this unstarted chunk (requesting re-observation) if it disappears or changes, '
        'keeping keys, camera, and local reactions active. Omit for promptless probes or ordinary actions.'))
    watch: WatchTrigger | None = None
    icon_watch: IconWatch | None = Field(default=None, description=(
        'Respond locally to named visual examples, even when their positions change. '
        'Only binds icons saved in this viewport, including this review.'))
    on_gauge: GaugeTrigger | None = Field(default=None, description=(
        'One local takeover sequence when a previously absent horizontal bar appears. '
        'Give its tight region, minimum bright run fraction min_fill and action.'))
    on_no_depletion: NoDepletionResponse | None = Field(default=None, description=(
        'With on_gauge.depletion_step or while measuring, try this action once if repeated base presses fail to verify any drop. '
        'Wait for ongoing visual confirmations and other responses. Re-arm after a verified drop. '
        'Include again on a new drive to keep monitoring.'))
    cues: list[ColorCue] = Field(default_factory=list, max_length=8,
        description='Priority order. Local one-shot responses to distinct color flashes during this policy.')
    observe_motion: bool = Field(default=False, description=(
        'Sample a one-shot action during timed movement, or intermediate angles of a stationary pan.'
    ))

    @property
    def turn_end_ms(self) -> int:
        if self.turns:
            return self.turns[-1].end_ms
        return self.pan_ms if (self.yaw or self.pitch or self.aim_x is not None or self.turn_deg is not None) else 0

    @property
    def survey(self) -> bool:
        return (self.view == 'pan' and self.observe_motion and self.yaw != 0 and not self.turns
                and not (self.keys or self.chunk or self.button or self.watch or self.icon_watch or self.cues or self.on_gauge))

    @property
    def motion_sample_ms(self) -> int | None:
        if (not self.observe_motion or self.view != 'pan' or self.button or self.watch
                or (self.keys and self.keys_ms is None) or not self.chunk or self.chunk.repeat):
            return None
        actions = [s.at_ms for s in self.chunk.steps if s.control not in self._movement]
        instant = min(actions, default=0) + 350
        # An explicit early review takes precedence over the optional historical sample.
        return instant if self.review_ms is None or instant < self.review_ms else None

    @property
    def review_delay_ms(self) -> int:
        """Sample the visible effect of a timed move or a short action, never pause local control."""
        if self.review_ms is not None:
            return self.review_ms
        if self.travel:
            delay = max(500, self.turn_end_ms + 250)
            # A finite turn around an obstacle can still be on its first
            # leg at 500 ms. Observe the final change in direction before
            # planning from the result. Do not wait out the last long hold.
            if (self.view == 'pan' and self.chunk and self.chunk.preempt_movement
                    and not self.chunk.repeat and not (self.button or self.watch or self.icon_watch
                                                       or self.cues or self.on_gauge or self.on_no_depletion)):
                controls = self.chunk.controls_used()
                if len(controls) > 1 and controls <= self._movement:
                    last_start = max(step.at_ms for step in self.chunk.steps)
                    delay = max(delay, last_start + 220)
            return delay
        sample = self.motion_sample_ms
        turn = self.turn_end_ms
        if sample is not None:
            return max(sample + 750, max(turn, self.chunk.duration_ms, self.keys_ms or 0) + 220)
        if self.keys_ms and self.view == 'pan' and not (self.watch or self.button or self.chunk):
            return max(turn, self.keys_ms) + 220
        if self.chunk and not self.watch and not self.chunk.repeat and not self.button:
            taps = [step for step in self.chunk.steps if step.control not in self._movement]
            if taps:
                # Observe the first action in a burst while the scheduler handles subsequent taps.
                return min(step.at_ms for step in taps) + 350
        if self.view != 'pan' or self.keys or self.button or self.watch:
            return 0
        if self.chunk and self.chunk.repeat:
            return 0
        duration = max(turn, self.chunk.duration_ms if self.chunk else 0)
        # Allow input-to-render latency and camera smoothing before the next remote review.
        return duration + 220 if duration else 0

    @model_validator(mode='after')
    def valid(self, info):
        if info.context and 'directions' in info.context:
            self._movement = validation_directions(info).keys
        if self.aim_x is not None or self.turn_deg is not None:
            if self.view != 'pan':
                raise ValueError('aim_x and turn_deg require view=pan.')
            if self.aim_x is not None and self.turn_deg is not None:
                raise ValueError('Specify either aim_x or turn_deg, not both.')
            if self.yaw or self.turns:
                raise ValueError('Omit yaw and turns when using aim_x or turn_deg.')
        if self.turns:
            if self.view != 'pan':
                raise ValueError('Timed turns require view=pan.')
            validate_turns(self.yaw, self.pitch, self.pan_ms, self.turns)
        if self.on_no_depletion:
            if self.on_gauge and not self.on_gauge.depletion_step:
                raise ValueError('Measuring unsuccessful inputs needs depletion_step.')
            action = self.on_gauge.action if self.on_gauge else self.chunk
            if not action or self.on_no_depletion.control not in action.controls_used():
                raise ValueError('Observe a control from the entry action or the current chunk.')
        if self.chunk_wait_ms is not None and self.chunk is None:
            raise ValueError('chunk_wait_ms requires a chunk.')
        if self.chunk_requires_unchanged and (self.chunk is None or self.chunk.repeat):
            raise ValueError('chunk_requires_unchanged requires a finite chunk.')
        if self.chunk_prompt is not None:
            if self.chunk is None or self.chunk.repeat:
                raise ValueError('chunk_prompt requires a finite chunk.')
            if self.chunk_prompt.control not in self.chunk.controls_used():
                raise ValueError('chunk_prompt.control must be used by drive.chunk.')
        if self.travel and not self.keys:
            raise ValueError('Travel requires movement keys.')
        if self.on_stillness and (not self.travel or self.on_stillness.repeat):
            raise ValueError('on_stillness requires travel and a finite response.')
        if self.stillness_yaw and not self.travel:
            raise ValueError('stillness_yaw requires travel.')
        if self.stillness_resume and (not self.travel or (self.on_stillness is None and not self.stillness_yaw)):
            raise ValueError('stillness_resume requires travel and on_stillness or stillness_yaw.')
        if self.keys_ms is not None and not self.keys:
            raise ValueError('keys_ms requires keys to release.')
        if len(self.keys) != len(set(self.keys)) or any(
                set(pair) <= set(self.keys) for pair in validation_directions(info).opposing):
            raise ValueError('Choose non-conflicting movement keys.')
        if (self.view == 'track') != (self.target is not None):
            raise ValueError('Only tracking requires a visible target.')
        if self.button and (self.view == 'search' or self.hold_ms >= self.interval_ms):
            raise ValueError('Button pulses are not allowed during search and need a release between pulses.')
        if self.button and self.button in self.keys:
            raise ValueError('Do not put the same mouse button in both keys and button.')
        if self.view == 'search' and any(c.startswith('mouse_') for chunk in (self.chunk, self.on_stillness)
                                         if chunk for c in chunk.controls_used()):
            raise ValueError('Mouse combat chunks are not allowed during search.')
        return self

    def authorize(self, scope):
        required = set(self.keys)
        if (self.view in ('search', 'track') or self.yaw != 0 or self.pitch != 0
                or self.turns or self.stillness_yaw != 0 or self.aim_x is not None or self.turn_deg is not None):
            required.add('move_relative')
        if self.button:
            required.add(self.button)
        if self.chunk:
            required.update(self.chunk.controls_used())
        if self.chunk_prompt is not None:
            required.add(self.chunk_prompt.control)
            if self.chunk_prompt.region is not None:
                self.chunk_prompt.region.check(scope.area.width, scope.area.height)
        if self.on_stillness:
            required.update(self.on_stillness.controls_used())
        if self.watch:
            required.add(self.watch.control)
        if self.icon_watch:
            self.icon_watch.region.check(scope.area.width, scope.area.height)
            required.update(b.control for b in self.icon_watch.bindings)
        if self.on_gauge:
            for region in self.on_gauge.regions:
                region.check(scope.area.width, scope.area.height)
            if self.on_gauge.remaining_bar:
                self.on_gauge.remaining_bar.region.check(scope.area.width, scope.area.height)
            required.update(self.on_gauge.action.controls_used())
        if self.on_no_depletion:
            required.update(self.on_no_depletion.action.controls_used())
        for cue in self.cues:
            required.update(cue.response().controls_used())
            if cue.depletion:
                required.update(cue.depletion.avoid)
            if cue.position_switch:
                required.add(cue.position_switch.control)
            if cue.after_hold:
                required.add(cue.after_hold.control)
            cue.region.check(scope.area.width, scope.area.height)
            if cue.requires:
                cue.requires.region.check(scope.area.width, scope.area.height)
        if not required.issubset(scope.controls):
            raise ComputerUseError('Live decision exceeds authorized game controls.')
        if self.target:
            self.target.check(scope.area.width, scope.area.height)
        if self.watch:
            self.watch.region.check(scope.area.width, scope.area.height)


def select_attack_button(d: Drive, match: DriveMatch, *, found: bool, confirmed: bool, down: set[str],
                         directions: Directions = STANDARD) -> str | None:
    if d.view == 'pan':
        return d.button
    box_h = match.box_norm[3] if match.box_norm is not None else 1.0
    in_melee = directions.forward not in d.keys or d.button in down or box_h >= 0.12 or match.scale_ratio >= 1.35
    # Stationary melee waits for tighter center aim (<=0.24) to avoid whiffing sideways; moving chase allows <=0.38.
    aim_limit = 0.38 if directions.forward in d.keys else 0.24
    return d.button if found and confirmed and match.offset is not None and abs(match.offset) <= aim_limit and in_melee else None


def resolve_wanted_controls(
    d: Drive,
    *,
    button: str | None,
    chunk_controls: set[str],
    suppress_move: bool,
    found: bool,
    is_reflex_chunk: bool,
    down: set[str],
    scope_controls,
    yaw_since_move: float,
    facing_align_until: float,
    next_press: float,
    release_at: float,
    now: float,
    match: DriveMatch | None = None,
    keys_expired: bool = False,
    directions: Directions = STANDARD,
    automatic_steps: bool = True,
    origins: dict[str, str] | None = None,
) -> tuple[list[str], float]:
    """Compute wanted controls for this 125Hz tick, arbitrating opposing directions by source priority."""
    forward, left, right = directions.forward, directions.left, directions.right
    box_h = match.box_norm[3] if (match is not None and match.box_norm is not None) else 0.0
    near_feet = match is not None and match.offset_y is not None and match.offset_y >= 0.24
    arrived = (
        d.view == 'track' and d.button is None and found and match is not None
        and (match.scale_ratio >= 1.65 if d.travel else (match.scale_ratio >= 1.40 or box_h >= 0.26 or near_feet))
    )

    # Arbitrate opposing pairs from Directions.opposing by source priority:
    # active chunk (reflex takeover or timed chunk step) > policy keys > button > automatic helpers.
    chunk_blocked = directions.conflicting(chunk_controls)
    active_chunk = [ctrl for ctrl in sorted(chunk_controls) if ctrl not in chunk_blocked]

    raw_keys = [] if (suppress_move or keys_expired) else [k for k in d.keys if not (arrived and k == forward)]
    keys_self_blocked = directions.conflicting(raw_keys).intersection(raw_keys)
    active_keys = [k for k in raw_keys if k not in chunk_blocked and k not in keys_self_blocked]
    keys_blocked = directions.conflicting(active_keys)

    button_active = bool(button and (now < release_at if button in down else now >= next_press))
    active_button = (
        button if button_active and button not in chunk_blocked and button not in keys_blocked else None
    )
    explicit_blocked = chunk_blocked | keys_blocked | (
        directions.conflicting((active_button,)) if active_button else frozenset()
    )
    explicit_controls = set(active_keys) | set(active_chunk) | ({active_button} if active_button else set())

    auto_controls: list[str] = []
    allow_auto = automatic_steps and not suppress_move and not is_reflex_chunk
    # 125Hz local obstacle sidestep: when running straight forward into a prop
    # (stuck=True, not arrived, no explicit lateral input, not under a reflex takeover), glide around its edge.
    if (
        allow_auto and not keys_expired and not arrived and match is not None and match.stuck
        and forward in active_keys and d.view != 'search' and d.yaw == 0 and not d.turns
        and not {left, right}.intersection(explicit_controls)
    ):
        sides = (left, right) if match.offset is not None and match.offset < 0 else (right, left)
        side = next((k for k in sides if k and k in scope_controls and k not in explicit_blocked), None)
        if side:
            auto_controls.append(side)

    can_align = (
        allow_auto and not directions.keys.intersection(d.keys)
        and not directions.keys.intersection(chunk_controls)
        and forward not in explicit_blocked
        and forward in scope_controls and d.view != 'search' and d.button is not None
    )
    if can_align and button and button not in down and now >= next_press:
        if d.view == 'track' or abs(yaw_since_move) >= FACING_YAW_THRESHOLD:
            facing_align_until = max(facing_align_until, now + FACING_ALIGN_HOLD_SEC)
    if can_align and now < facing_align_until and forward not in active_keys and forward not in auto_controls:
        auto_controls.append(forward)

    wanted: list[str] = [*active_keys, *auto_controls]
    if origins is not None:
        origins.update((k, 'keys') for k in active_keys)
        origins.update((k, 'automatic') for k in auto_controls)
    for ctrl in active_chunk:
        if origins is not None:
            origins[ctrl] = 'shared' if ctrl in wanted else 'chunk'
        if ctrl not in wanted:
            wanted.append(ctrl)
    if active_button:
        if active_button not in wanted:
            wanted.append(active_button)
            if origins is not None:
                origins[active_button] = 'button'
        elif origins is not None:
            origins[active_button] = 'shared'
    return wanted, facing_align_until


def update_track_runaway(runaway_yaw: float, dx: int, offset_x: float) -> tuple[float, bool]:
    """Detect positive-feedback camera spin (e.g. tracker locked onto player/HUD/side wall) and abort."""
    if abs(offset_x) < 0.12 or dx * runaway_yaw < 0:
        return 0.0, False
    if abs(offset_x) >= 0.14:
        runaway_yaw += dx
        if abs(runaway_yaw) >= MAX_TRACK_RUNAWAY_COUNTS:
            return runaway_yaw, True
    return runaway_yaw, False


@dataclass(frozen=True)
class DriveMatch(Match):
    generation: int
    offset: float | None
    status_revision: int = 0
    offset_y: float | None = None
    box_norm: tuple[float, float, float, float] | None = None
    velocity: tuple[float, float] = (0.0, 0.0)
    scale_ratio: float = 1.0
    coasting: bool = False
    tracker_score: float = 0.0
    tracker_backend: str = 'none'
    tracker_provider: str = 'none'
    tracker_ms: float = 0.0
    motion_sample: MovementSample | None = None
    flow_dx_norm: float = 0.0
    stuck: bool = False
    sector_flow_px: tuple[float, float, float] | None = None
    threat_flash: bool = False
    hit_detected: bool = False
    watch_triggered: bool = False
    icon_hit: IconHit | None = None
    cue_edges: tuple[CueEdge, ...] = ()
    cue_levels: tuple[tuple[int, float], ...] = ()
    cue_diagnostics: tuple[dict, ...] = ()
    resources: tuple[BarReading, ...] = ()
    response_levels: tuple[tuple[int, float], ...] = ()
    counts_per_revolution: int | None = None
    panorama_matches: int = 0
    gauge: GaugeReading | None = None
    prompt_gate: PromptGateReading | None = None
    inspection_yaw: int = 0
