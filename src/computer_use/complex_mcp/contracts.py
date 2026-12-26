"""Strict Pydantic contracts for Computer Use Complex Mode (Coach + 60Hz Live + FastPilot)."""
from __future__ import annotations

from typing import Any, Literal, Self

from pydantic import Field, model_validator

from ..realtime.contracts import Box, Contract, LivePolicy, inline_schema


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
    probe_rois: dict[str, Box] | None = Field(
        default=None,
        description='Optional up to 6 named screenshot-pixel ROIs (e.g. boss_hp, player_hp, boss_guard, arena) for 5Hz FlightRecorder telemetry.',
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
        if self.probe_rois is not None and len(self.probe_rois) > 6:
            raise ValueError('At most 6 probe_rois are allowed.')
        if self.status == 'continue':
            if self.route == 'live_policy' and self.policy is None:
                raise ValueError('route="live_policy" requires a non-null policy when status="continue".')
            if self.route in ('fast_actor_live', 'fast_actor_desktop') and not (self.fast_actor_goal or '').strip():
                raise ValueError(f'route="{self.route}" requires a non-empty fast_actor_goal when status="continue".')
        elif self.status == 'completed':
            if not (self.goal_evidence or '').strip():
                raise ValueError('status="completed" requires concrete goal_evidence.')
        return self


def complex_plan_tool_schema(controls: tuple[str, ...]) -> dict[str, Any]:
    """Return function-calling schema for the Coach model (omits optional-with-default fields from required)."""
    return {
        'type': 'function',
        'name': 'submit_complex_plan',
        'description': (
            f'Submit the next autonomous tactical plan. Authorized game controls: {", ".join(controls)}.'
        ),
        'strict': False,
        'parameters': inline_schema(ComplexPlan, require_all=False),
    }
