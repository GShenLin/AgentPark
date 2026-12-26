"""Coach-in-the-Loop visual strategist built on OpenAIResponsesFastVisionClient (CurlHttpTransport)."""
from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from src.computer_use_settings import ComputerUseSettings
from ..fast_actor.contracts import FastActorConfig, GoalCheckResult
from ..fast_actor.runtime import resolve_default_fast_vision
from ..fast_actor.vision_client import OpenAIResponsesFastVisionClient
from ..fast_actor.vision_response import VisualResponseError
from ..realtime.flight_recorder import FlightKeyframe
from .contracts import ComplexPlan, complex_plan_tool_schema

COACH_SYSTEM_INSTRUCTIONS = (
    'You are AgentPark Complex Mode Coach: an autonomous visual strategist that supervises a 60Hz/125Hz real-time '
    'game controller (LiveGameSession + LocalReflex + named SubPolicy modes + 5Hz FlightRecorder) and a fast desktop/game '
    'pilot (FastDesktopActor).\n'
    'Each round you receive:\n'
    '- The overarching goal, mode hint, viewport dimensions, and any LIVE OPERATOR CORRECTIONS (highest priority!).\n'
    '- Prior round outcomes and 5Hz FlightRecorder telemetry (bar fill, arena luma, flash ratios, reflex & mode events).\n'
    '- Keyframes captured across the previous round (round_start, dark_drop, bar_drop, mode switches, and latest frame).\n'
    '\n'
    'Choose the best route for the CURRENT screen and call submit_complex_plan:\n'
    '1. route="live_policy" (DEFAULT & PREFERRED for all 3D gameplay — BOTH combat AND fast exploration/sprinting/turning!):\n'
    '   - Keeps the persistent 60Hz/125Hz LiveGameSession + 5Hz FlightRecorder hot with ZERO restart overhead.\n'
    '   - 3D EXPLORATION & OBSTACLE DISCIPLINE (CRITICAL!):\n'
    '     * DECOUPLE turning/unstuck from sprinting! NEVER combine a large camera turn + long W+Shift sprint in the same round.\n'
    '     * When facing a wall/rubble/off-course OR when FlightRecorder reports stuck=true / stuck_obstacle / low avg_motion (<0.02):\n'
    '       run a SHORT recovery round (review_after_sec=2) using ONLY pure backout/sidestep (move=["s"] or ["a"]/["d"], NO "w")\n'
    '       and/or a moderate camera turn (|camera_dx|<=260, |camera_dy|<=60) so you see the cleared view before sprinting!\n'
    '     * Only sprint forward (move=["w","shift"], move_ms=1600..2600, review_after_sec=3) AFTER the latest frame confirms a\n'
    '       wide, unobstructed path dead ahead! FlightRecorder automatically stops movement and wakes you early (~0.85s) if stuck.\n'
    '     * Camera clipping near walls/cliffs: if turning toward a landmark slams the camera into a nearby rock/wall, first walk\n'
    '       1.0-1.5s into the VISIBLE open space to gain clearance from the wall BEFORE turning back toward the landmark!\n'
    '     * Camera calibration (CRITICAL!): camera_dx/camera_dy are raw OS mouse counts (usually 2x-4x MORE sensitive than screen\n'
    '       pixels — NEVER pass a screen-pixel offset directly as camera_dx!). Start with SMALL turns: |camera_dx| in 60..140 to\n'
    '       center a visible landmark, 180..260 for a ~90° scan; |camera_dy| in 30..60 (negative tilts UP, positive tilts DOWN).\n'
    '       Use last_sub_result.camera and last_sub_result.pan_shift_pct (measured % of screen width panned!) to self-calibrate\n'
    '       exact sensitivity so you NEVER oscillate left-right!\n'
    '   - For active real-time combat and boss fights: use review_after_sec (10-18s), design a strong base LivePolicy with\n'
    '     opening_actions (one-shot lock-on/heal/engage), repeating actions (repeat=true), and up to 8 60Hz LocalReflex triggers\n'
    '     (red_flash, blue_flash, purple_flash, gold_flash, white_flash, bright_spike, bar_below, luma_below, optional\n'
    '     gate_region/gate_bar_below, optional pause_actions_ms, optional switch_mode).\n'
    '   - Use named SubPolicy modes (e.g. burst, heal, dark_evade, punish) switched at 60Hz via LocalReflex.switch_mode and\n'
    '     exited automatically via duration_ms or return_when (luma_above / bar_above + return_hold_ms) + priority.\n'
    '   - Supply up to 6 probe_rois (e.g. boss_hp, boss_guard, player_hp, player_guard, center_arena) in screenshot pixels\n'
    '     so FlightRecorder measures exact bar drops, luma drops, and flash ratios on every round.\n'
    '   - CRITICAL PITFALLS TO AVOID:\n'
    '     * NEVER place gate_bar_below on a bar ROI that overlaps a colored attack flash (e.g. red explosion overlapping a guard bar).\n'
    '     * NEVER put a toggle lock-on button (like mouse_middle) inside repeat=true actions — put it in opening_actions once.\n'
    '     * When a player dies, respawns, enters a cutscene, or faces a menu/loading screen, NEVER return status="blocked"!\n'
    '       Dismiss prompts or wait briefly and keep progressing.\n'
    '2. route="fast_actor_live": Use ONLY for multi-step in-game menus, title/save screens, or cursor-driven dialogs where\n'
    '   short visual clicking/menu stepping is needed (keep fast_actor_steps small: 3-6). Do NOT use fast_actor_live for\n'
    '   3D walking, camera aiming, or combat!\n'
    '3. route="fast_actor_desktop": Use when the target window is a regular Windows app, launcher, browser, or OS dialog.\n'
    '\n'
    'Iterative improvement discipline:\n'
    '- Compare keyframes and FlightRecorder telemetry across rounds. If your previous policy took heavy damage, missed parries,\n'
    '  failed to punish stagger/dark phases, or got stuck, diagnose the exact root cause and change ROI coordinates, thresholds,\n'
    '  delay_ms/hold_ms, action chains, or SubPolicy modes concretely — do not repeat a failing policy unchanged.\n'
    '- Always obey live operator corrections/hints immediately.\n'
    '- Return status="completed" ONLY when the latest frame visibly proves the full goal is achieved (e.g. boss defeated / stage\n'
    '  cleared / requested UI state reached) and cite concrete visual evidence in goal_evidence.'
)


def resolve_coach_config(settings: ComputerUseSettings) -> FastActorConfig:
    """Build FastActorConfig for the Coach model strictly from ComputerUseSettings."""
    cx = settings.complex
    provider_id = cx.coach_provider_id.strip() or settings.provider_id.strip()
    model = cx.coach_model.strip() or settings.model.strip()
    if not provider_id or not model:
        auto_p, auto_m = resolve_default_fast_vision()
        provider_id = provider_id or auto_p
        model = model or auto_m
    effort = cx.coach_reasoning_effort if cx.coach_provider_id.strip() else (cx.coach_reasoning_effort or settings.reasoning_effort)
    return FastActorConfig(
        provider_id=provider_id,
        model=model,
        reasoning_effort=effort,
        max_steps=settings.desktop_steps,
        enable_hud=settings.enable_hud,
        use_websocket=settings.use_websocket,
        stream_steps=settings.stream_steps,
        live_review_interval_ms=settings.live_review_interval_ms,
    )


def resolve_actor_config(settings: ComputerUseSettings, *, steps: int, mode_route: str) -> FastActorConfig:
    """Build FastActorConfig for a bounded FastDesktopActor sub-phase."""
    provider_id = settings.provider_id.strip()
    model = settings.model.strip()
    if not provider_id or not model:
        auto_p, auto_m = resolve_default_fast_vision()
        provider_id = provider_id or auto_p
        model = model or auto_m
    return FastActorConfig(
        provider_id=provider_id,
        model=model,
        reasoning_effort=settings.reasoning_effort,
        max_steps=max(1, int(steps)),
        enable_hud=settings.enable_hud,
        enable_human_guard=False,
        use_websocket=settings.use_websocket,
        stream_steps=settings.stream_steps,
        mode='drive',
        scope='window' if mode_route == 'fast_actor_live' else 'desktop',
        live_review_interval_ms=settings.live_review_interval_ms,
    )


class CoachClient:
    """High-level strategic visual planner using OpenAIResponsesFastVisionClient."""

    def __init__(
        self,
        settings: ComputerUseSettings,
        *,
        vision_client: OpenAIResponsesFastVisionClient | None = None,
    ) -> None:
        self.config = resolve_coach_config(settings)
        self._client = vision_client or OpenAIResponsesFastVisionClient(self.config)

    def close(self) -> None:
        close_fn = getattr(self._client, 'close', None)
        if callable(close_fn):
            close_fn()

    def plan_round(
        self,
        *,
        goal: str,
        mode_hint: str,
        controls: tuple[str, ...],
        viewport: tuple[int, int],
        round_index: int,
        max_rounds: int,
        steering_notes: list[str],
        prior_rounds: list[dict[str, Any]],
        telemetry_summary: dict[str, Any],
        keyframes: list[FlightKeyframe],
        last_sub_result: dict[str, Any] | None,
        retry_note: str,
        cancel: Any = None,
    ) -> ComplexPlan:
        lines = [
            f'Goal: {goal}',
            f'Round: {round_index}/{max_rounds} | Mode hint: {mode_hint} | Viewport: {viewport[0]}x{viewport[1]}',
            f'Authorized game controls: {", ".join(controls)}',
        ]
        if steering_notes:
            lines.append('CURRENT LIVE OPERATOR HINT (HIGHEST PRIORITY, SUPERSEDES EARLIER HINTS):')
            lines.extend(f'  * {note}' for note in steering_notes[-2:])
        if last_sub_result:
            lines.append('Last sub-phase result: ' + json.dumps(last_sub_result, ensure_ascii=False))
        if prior_rounds:
            lines.append('Prior rounds:')
            lines.extend('  - ' + json.dumps(item, ensure_ascii=False) for item in prior_rounds[-5:])
        if telemetry_summary:
            lines.append('FlightRecorder telemetry: ' + json.dumps(telemetry_summary, ensure_ascii=False))
        if retry_note:
            lines.append(f'Validation/Verifier note: {retry_note}')

        images: list[tuple[str, str, str]] = [
            (f'frame_{idx + 1} (t={kf.t_sec}s, reason={kf.reason}, {kf.width}x{kf.height})', kf.mime_type, kf.b64_data)
            for idx, kf in enumerate(keyframes)
            if kf.b64_data
        ]
        data = self._client._invoke_tool(
            instructions=COACH_SYSTEM_INSTRUCTIONS,
            tool=complex_plan_tool_schema(controls),
            prompt_text='\n'.join(lines),
            images=images,
            cancel=cancel,
        )
        try:
            return ComplexPlan.model_validate(data)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = '.'.join(str(p) for p in first.get('loc', ()))
            raise VisualResponseError(f'Invalid ComplexPlan at {loc or "root"}: {first["msg"]}') from exc

    def verify_goal(
        self,
        *,
        goal: str,
        claim: str,
        images: list[tuple[str, str, str]],
        cancel: Any = None,
    ) -> GoalCheckResult:
        return self._client.verify_goal(goal=goal, claim=claim, image=images, cancel=cancel)
