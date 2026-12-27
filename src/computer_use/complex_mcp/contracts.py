"""Strict Pydantic contracts for Computer Use Complex Mode (Coach + 60Hz Live + FastPilot)."""
from __future__ import annotations

from typing import Any, Literal, Self

from pydantic import Field, model_validator

from ..realtime.contracts import Box, Contract, LivePolicy, inline_schema


class NavSegment(Contract):
    """Single deterministic movement/turn segment inside ComplexPlan.nav_queue."""

    turn_deg: list[float] | None = Field(default=None, min_length=2, max_length=2)
    look_at: list[float] | None = Field(default=None, min_length=2, max_length=2)
    move: list[Literal['w', 'a', 's', 'd', 'shift']] = Field(default_factory=list, max_length=3)
    move_steps: float | None = Field(default=None, ge=0.5, le=15.0)
    approach_target: list[float] | None = Field(default=None, min_length=2, max_length=2)


class ComplexPlan(Contract):
    """Single tactical round plan emitted by the Coach model."""

    status: Literal['continue', 'completed', 'blocked'] = Field(
        description='continue=execute next round; completed=goal visibly achieved; blocked=unrecoverable external blocker.'
    )
    diagnosis: str = Field(
        min_length=1,
        max_length=800,
        description='Concise factual diagnosis of the current screen, telemetry, and why prior tactics worked or failed.',
    )
    strategy_note: str | None = Field(
        default=None,
        max_length=500,
        description='Short tactical intent for this round (shown in cu_complex_status).',
    )
    route: Literal['live_policy', 'fast_actor_live', 'fast_actor_desktop'] = Field(
        default='live_policy',
        description='live_policy=persistent 60Hz/125Hz reflex+SubPolicy combat; fast_actor_live=short closed-loop game navigation/menus/respawn; fast_actor_desktop=Windows desktop UI.',
    )
    policy: LivePolicy | None = Field(
        default=None,
        description='Required when status="continue" and route="live_policy".',
    )
    look_at: list[float] | None = Field(
        default=None,
        min_length=2,
        max_length=2,
        description='Optional normalized [x, y] (0.0..1.0) screen target to center using calibrated mouse sensitivity (overrides camera_dx/camera_dy).',
    )
    turn_deg: list[float] | None = Field(
        default=None,
        min_length=2,
        max_length=2,
        description='Optional semantic [yaw_deg, pitch_deg] turn (+right/-left, +down/-up) compiled via closed-loop 360-degree camera ruler (overrides camera_dx/camera_dy).',
    )
    move_steps: float | None = Field(
        default=None,
        ge=0.5,
        le=15.0,
        description='Optional semantic travel distance in character body-lengths (1 step ≈ 1.5m; 0.5..15.0) compiled into calibrated move_ms based on walk vs sprint (shift) pace ruler.',
    )
    approach_target: list[float] | None = Field(
        default=None,
        min_length=2,
        max_length=2,
        description='Optional normalized [x, y] (0.0..1.0) visual landmark/opening to lock onto with 8Hz closed-loop steering while walking/sprinting (eliminates drift on curved stairs/doorways).',
    )
    auto_avoid: bool = Field(
        default=True,
        description='When true during forward locomotion, automatically performs up to 2 brief 340ms lateral obstacle slides on snag before waking Coach (set false on narrow cliff edges).',
    )
    replay_route: bool = Field(
        default=False,
        description='When true with route="live_policy" and telemetry reports a matched recorded visual route, fast-replay up to 5 verified breadcrumb steps locally (auto-stops if combat HUD appears).',
    )
    nav_queue: list[NavSegment] | None = Field(
        default=None,
        max_length=3,
        description='Optional 1-3 deterministic chained navigation segments (e.g. sidestep -> turn -> sprint N steps) executed back-to-back with ZERO LLM pause and ZERO overshoot.',
    )
    stop_on_prompt: bool = Field(
        default=False,
        description='When true during non-repeating movement, immediately release WASD and wake Coach within ~30ms when a crisp on-screen interact key badge appears.',
    )
    scan_360: bool = Field(
        default=False,
        description='When true with route="live_policy", execute one fast ~1.6s stationary 4-way 360-degree camera sweep (FRONT/RIGHT/BACK/LEFT) and return all 4 labeled views next round with heading restored to FRONT. Use on entering a new chamber, after a climb/vault, or whenever exits are unclear.',
    )
    prompt_roi: Box | None = Field(
        default=None,
        description='Optional screenshot-pixel ROI to monitor for stop_on_prompt (defaults to center screen band).',
    )
    memory_note: str | None = Field(
        default=None,
        max_length=240,
        description='Optional durable spatial/landmark fact to persist across rounds (e.g. decoy landmark vs real target, already-looted area).',
    )
    probe_rois: dict[str, Box] | None = Field(
        default=None,
        description='Optional up to 6 named screenshot-pixel ROIs (e.g. boss_hp, player_hp, arena) for 5Hz telemetry. Pass {} to clear stale combat ROIs during exploration.',
    )
    on_wait_stance: Literal['keep', 'brake', 'defensive'] = Field(
        default='keep',
        description='Input safety stance while waiting for next Coach plan: keep=leave current policy running; brake/defensive=stop advancing & blind combos while keeping 60Hz reflexes/modes armed.',
    )
    on_combat_policy: LivePolicy | None = Field(
        default=None,
        description='Optional pre-armed combat LivePolicy persisted across navigation rounds: the instant a verified boss/enemy HUD bar appears, the controller switches into this full 60Hz combat/reflex/heal policy in <20ms locally without waiting 5s for Coach!',
    )
    on_prompt_key: str | None = Field(
        default=None,
        max_length=24,
        description='Optional pre-armed interact key (e.g. "space", "e", "f") to tap automatically once when stop_on_prompt=true detects an interact badge, saving a full Coach round.',
    )
    fast_actor_goal: str | None = Field(
        default=None,
        max_length=800,
        description='Required when status="continue" and route is fast_actor_live or fast_actor_desktop.',
    )
    fast_actor_steps: int | None = Field(
        default=6,
        ge=1,
        le=10,
        description='Step budget (1-10) for one Coach-supervised FastDesktopActor sub-phase.',
    )
    review_after_sec: int | None = Field(
        default=None,
        ge=2,
        le=120,
        description='Optional live_policy execution window in seconds (2-120) before next Coach review.',
    )
    goal_evidence: str | None = Field(
        default=None,
        max_length=500,
        description='Required when status="completed". Concrete visual evidence proving goal completion.',
    )

    @model_validator(mode='after')
    def _validate_plan(self) -> Self:
        if self.look_at is not None and self.turn_deg is not None:
            raise ValueError('Set at most one of look_at or turn_deg per round.')
        if self.look_at is not None:
            if not (0.0 <= float(self.look_at[0]) <= 1.0 and 0.0 <= float(self.look_at[1]) <= 1.0):
                raise ValueError('look_at coordinates must be normalized in [0.0, 1.0].')
        if self.turn_deg is not None:
            if not (-180.0 <= float(self.turn_deg[0]) <= 180.0 and -60.0 <= float(self.turn_deg[1]) <= 60.0):
                raise ValueError('turn_deg must be within yaw [-180, 180] and pitch [-60, 60].')
        if self.approach_target is not None:
            if not (0.0 <= float(self.approach_target[0]) <= 1.0 and 0.0 <= float(self.approach_target[1]) <= 1.0):
                raise ValueError('approach_target coordinates must be normalized in [0.0, 1.0].')
        if self.probe_rois is not None and len(self.probe_rois) > 6:
            raise ValueError('At most 6 probe_rois are allowed.')
        if self.status == 'continue':
            if (self.scan_360 or self.replay_route) and self.route != 'live_policy':
                raise ValueError('scan_360/replay_route requires route="live_policy".')
            if self.route == 'live_policy' and self.policy is None and not self.scan_360 and not self.replay_route and not self.nav_queue:
                raise ValueError('route="live_policy" requires a non-null policy when status="continue".')
            if self.route in ('fast_actor_live', 'fast_actor_desktop') and not (self.fast_actor_goal or '').strip():
                raise ValueError(f'route="{self.route}" requires a non-empty fast_actor_goal when status="continue".')
        elif self.status == 'completed':
            if not (self.goal_evidence or '').strip():
                raise ValueError('status="completed" requires concrete goal_evidence.')
        return self


def complex_plan_tool_schema(controls: tuple[str, ...]) -> dict[str, Any]:
    """Return function-calling schema for the Coach model (omits optional-with-default fields from required)."""
    params = inline_schema(ComplexPlan, require_all=False)
    policy_prop = (params.get('properties') or {}).get('policy')
    if isinstance(policy_prop, dict):
        for branch in (policy_prop, *(policy_prop.get('anyOf') or [])):
            if isinstance(branch, dict) and isinstance(branch.get('properties'), dict):
                branch['properties'].pop('review_after_ms', None)
    return {
        'type': 'function',
        'name': 'submit_complex_plan',
        'description': (
            f'Submit the next autonomous tactical plan. Authorized game controls: {", ".join(controls)}.'
        ),
        'strict': False,
        'parameters': params,
    }
