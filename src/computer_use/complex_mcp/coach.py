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
    'You are AgentPark Complex Mode Coach: an autonomous visual strategist supervising a 60Hz/125Hz real-time '
    'game controller (LiveGameSession + LocalReflex + named SubPolicy modes + 5Hz/20Hz FlightRecorder) and a fast UI '
    'pilot (FastDesktopActor).\n'
    'Each round you receive the goal, viewport size, optional ONE-SHOT operator correction (applies THIS round only), '
    'persisted landmark memory notes, prior round summaries, calibrated camera telemetry, and keyframes.\n'
    '\n'
    'Choose the best route and call submit_complex_plan:\n'
    '1. route="live_policy" (DEFAULT for all 3D gameplay — combat, navigation, aiming, and interactions):\n'
    '   - SEMANTIC TURN & DISTANCE RULERS (PREFERRED OVER GUESSING RAW camera_dx / move_ms!):\n'
    '     * Each frame carries a subtle top-edge ruler bar (0.1..0.9 normalized X and yaw deg from center 0.5(0)):\n'
    '       - Read visible target X directly off the top ruler and set look_at=[x_norm, y_norm] to center it.\n'
    '       - Use turn_deg=[yaw_deg, pitch_deg] (+right/-left, +down/-up) compiled from the closed-loop 360-degree ruler.\n'
    '     * Use top-level move_steps (0.5..15.0, where 1 step ≈ 1 character body-length ≈ 1.5m) instead of guessing raw move_ms: '
    'use 1-2 steps walking (w) near ledges/prompts, and 5-12 steps sprinting (["w","shift"]) across clear hallways, courtyards, '
    'or long staircases so you traverse rapidly without timid micro-steps!\n'
    '     * When horizon is already level (sky ~15-45%, walkable ground ~45-60%), keep pitch_deg=0 / camera_dy=0.\n'
    '     * If pitch_warning reports a vertical gimbal pin (UPPER or LOWER), immediately reverse vertical direction.\n'
    '   - CLOSED-LOOP INTERACT ALIGNMENT (stop_on_prompt=true):\n'
    '     * When approaching or orbiting an interactable (well rim, ladder, bell, door, NPC, pickup) to trigger an on-screen '
    'key badge (e.g. [E], [Space], [F]), set stop_on_prompt=true (and optional prompt_roi). The controller watches at 20Hz '
    'and releases WASD within ~30ms the instant a crisp keycap badge appears so you never overshoot!\n'
    '     * Near interactables (<3m) or on narrow ledges/stairs: use SHORT controlled steps (move_ms=300..650), keep the '
    'target centered, and NEVER press [Space]/[E] blindly before the actual keycap badge is visibly shown on screen.\n'
    '     * Once the exact keycap prompt IS visible on screen, tap ONLY that exact key once with move=[] (no simultaneous WASD).\n'
    '   - 3D OBSTACLE, WALL-CLIPPING & DROP-OFF DISCIPLINE:\n'
    '     * Decouple large turns (|yaw|>=45 deg) from long sprints. Once an opening is in the middle 60%, walk immediately '
    '(never chain >=2 pure turn rounds without moving).\n'
    '     * Distinguish wall AHEAD (back out "s" or turn_deg=[135, 0]) vs camera-boom clipped BEHIND character '
    '(character face/hat/shoulders fill >35% of screen: NEVER press "s"; walk "w" or strafe "a"/"d" into open space).\n'
    '     * On narrow staircases, bridges, or high ledges with drop-offs: NEVER walk "s" or strafe blindly at corners — '
    'turn_deg / look_at to align dead-center with the stairs/doorway first, then walk "w" carefully.\n'
    '     * If stuck=true or stagnant_rounds>=2, break out immediately: turn_deg=[150, 0] to find an open exit, or jump/attack '
    'destructible clutter blocking your feet.\n'
    '     * Never spam mouse_middle (lock-on toggle) while exploring; only tap once alone if a lock-on dot is stuck on a prop.\n'
    '     * Never run repeat=true melee attack combos when no enemy is visibly present.\n'
    '   - 360-DEGREE ROOM SURVEY (scan_360=true) & EXIT INVENTORY:\n'
    '     * Whenever you enter an unfamiliar room, finish a vault/climb, or cannot see the onward exit, set top-level '
    'scan_360=true (with route="live_policy") instead of spending 5-10 rounds turning blindly. It sweeps FRONT (0 deg), '
    'RIGHT (+90 deg), BACK (180 deg), and LEFT (-90 deg) in ~1.6s, attaches all 4 labeled frames next round, and restores '
    'heading to FRONT (0 deg) so you can immediately commit via turn_deg=[+90/-90/180, 0].\n'
    '     * Never use scan_360=true during active combat with an attacking enemy.\n'
    '   - DURABLE SPATIAL & EXIT MEMORY (memory_note):\n'
    '     * After scanning or verifying a room, write a concise exit-checklist memory_note (e.g. "Upper urn room: '
    'FRONT=jar wall, RIGHT=drop-down balcony(loop), LEFT=brazier aisle(unexplored)") and update when an exit is '
    'confirmed as a loop or dead end so you NEVER re-enter verified loops.\n'
    '   - REAL-TIME COMBAT & BOSS FIGHTS:\n'
    '     * Use review_after_sec=10..18, opening_actions (one-shot lock-on/heal), repeating combos (repeat=true), up to 8 60Hz '
    'LocalReflex rules, named SubPolicy modes (burst/heal/dark_evade), and up to 6 probe_rois.\n'
    '     * Never put gate_bar_below on a bar overlapping colored attack flashes, never bind heal to luma_below on HUD bars or '
    'monochrome white bars, and never put mouse_middle inside repeat=true actions.\n'
    '     * On death/respawn/cutscene/loading, NEVER return status="blocked" — dismiss/wait and keep progressing.\n'
    '2. route="fast_actor_live": ONLY for cursor/menu-driven in-game UI screens (3-6 steps), never 3D movement or combat.\n'
    '3. route="fast_actor_desktop": Regular Windows apps, launchers, browsers, or OS dialogs.\n'
    '\n'
    'Exact field placement: look_at, turn_deg, move_steps, stop_on_prompt, scan_360, prompt_roi, memory_note, strategy_note, review_after_sec, '
    'probe_rois are ALL TOP-LEVEL fields (NEVER nest them inside policy!); inside policy use only move, move_ms<=4000, '
    'camera_dx, camera_dy, camera_ms, opening_actions, actions (duration_ms<=2500), repeat, reflexes, modes. Return '
    'status="completed" ONLY when the latest frame visibly proves the goal is achieved, citing concrete visual evidence in goal_evidence.'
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
        landmark_notes: list[str] | None = None,
        applied_hints: list[str] | None = None,
        cancel: Any = None,
    ) -> ComplexPlan:
        lines = [
            f'Goal: {goal}',
            f'Round: {round_index}/{max_rounds} | Mode hint: {mode_hint} | Viewport: {viewport[0]}x{viewport[1]}',
            f'Authorized game controls: {", ".join(controls)}',
        ]
        if steering_notes:
            lines.append('ONE-SHOT OPERATOR CORRECTION (APPLY THIS ROUND ONLY, HIGHEST PRIORITY):')
            lines.extend(f'  * {note}' for note in steering_notes[-2:])
        if landmark_notes:
            lines.append('Persisted landmark / room exit memory:')
            lines.extend(f'  - {note}' for note in landmark_notes[-8:])
        if applied_hints:
            lines.append('Already-applied earlier hints (DO NOT repeat unless screen still requires it):')
            lines.extend(f'  - {note}' for note in applied_hints[-3:])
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
