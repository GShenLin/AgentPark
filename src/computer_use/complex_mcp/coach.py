"""Coach-in-the-Loop visual strategist built on OpenAIResponsesFastVisionClient (CurlHttpTransport)."""
from __future__ import annotations

import base64
from io import BytesIO
import json
from typing import Any

from PIL import Image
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
    '   - 8Hz SEMANTIC WALKABLE-SURFACE LANE-KEEPING & ANTI-LOOP 2D ODOMETRY:\n'
    '     * During forward sprints and nav_queue, local 8Hz SegFormer-B0 ADE20K (~14.5ms CPU) automatically keeps you centered '
    'on STAIRS, FLOORS, and DOORWAYS while steering clear of walls, rocks, and jar racks.\n'
    '     * Check telemetry.odometry (pos_steps, cell_visits, dir_visits, unexplored_dirs, loop_warning): if loop_warning fires '
    'or cell_visits >= 3, STOP re-entering visited corners and commit to an unexplored bearing (0 visits)!\n'
    '   - MULTI-SEGMENT DETERMINISTIC QUEUE (nav_queue — PREFERRED FOR 2-3 STEP TURN/BYPASS/STAIR COMBOS!):\n'
    '     * Whenever you see a clear 2-3 step maneuver (e.g. sidestep right -> turn -90 deg left -> sprint 7 steps up stairs), '
    'pack all 2-3 segments into top-level nav_queue=[...] so they execute back-to-back with ZERO LLM pause and stop cleanly '
    'at the target without overshooting!\n'
    '   - SEMANTIC TURN & DISTANCE RULERS (PREFERRED OVER GUESSING RAW camera_dx / move_ms!):\n'
    '     * Each frame carries subtle top-edge X/yaw (0.1..0.9 & deg) and left-edge Y (.2..8) ruler ticks:\n'
    '       - Read visible target [x_norm, y_norm] directly off both rulers for look_at=[x_norm, y_norm].\n'
    '       - Use turn_deg=[yaw_deg, pitch_deg] (+right/-left, +down/-up) compiled from the calibrated 360/pitch rulers; '
    'if the view pitches sharply into ceiling or floor, immediately level it with turn_deg=[0, +18] or [0, -18].\n'
    '     * Use top-level move_steps (0.5..15.0, where 1 step ≈ 1 character body-length ≈ 1.5m) instead of guessing raw move_ms: '
    'use 1-2 steps walking (w) near ledges/prompts, and 5-12 steps sprinting (["w","shift"]) across clear hallways, courtyards, '
    'or long staircases so you traverse rapidly without timid micro-steps!\n'
    '     * DEPTH-GUIDED 3D CORRIDOR STEERING (approach_target=[x, y]) & AUTO-AVOID: when sprinting through stairs, '
    'corridors, or doorways, set approach_target=[x_norm, y_norm] on your chosen opening — a 4Hz monocular 3D depth pilot '
    'steers away from close walls/boulders toward the deepest open lane (+/-22 deg bounded) without drifting on stone textures! '
    'Keep auto_avoid=true (default) on corridors/stairs for automatic depth-guided lateral step-around; set auto_avoid=false '
    'ONLY on narrow cliff drops.\n'
    '     * If pitched sharply into ceiling/roof/floor, immediately level via turn_deg=[0, +25] or [0, -25] '
    '(you may combine turn_deg=[0, +25] directly with scan_360=true to level first and sweep in one round).\n'
    '     * SPARSE ORB LANDMARK RUNBACK (replay_route=true): if telemetry reports matched_route (ORB landmark graph shortest '
    'path to target/arena after respawn), immediately set replay_route=true to auto-align and fast-replay verified steps!\n'
    '     * When horizon is already level (sky ~15-45%, walkable ground ~45-60%), keep pitch_deg=0 / camera_dy=0.\n'
    '     * If pitch_warning reports a vertical gimbal pin (UPPER or LOWER), immediately reverse vertical direction.\n'
    '   - EVENT-DRIVEN PRE-ARMED HANDOFFS (on_combat_policy & on_prompt_key — ZERO 5s FREEZE ON BOSS/INTERACT!):\n'
    '     * Once during exploration toward a known Boss/combat arena, set top-level on_combat_policy={...} (your full 60Hz '
    'reflex + heal SubPolicy + lock-on + combo policy). It persists across navigation rounds: the instant a verified boss/enemy '
    'bar appears on screen, the engine switches into full combat in <20ms locally instead of standing still for 5s taking hits!\n'
    '     * When approaching a known interactable with stop_on_prompt=true, you may set on_prompt_key="space"/"e"/"f" so the '
    'controller stops and taps the interact key immediately locally, saving an entire Coach round.\n'
    '   - CLOSED-LOOP INTERACT ALIGNMENT (stop_on_prompt=true):\n'
    '     * When approaching or orbiting an interactable (well rim, ladder, bell, door, NPC, pickup) to trigger an on-screen '
    'key badge (e.g. [E], [Space], [F]), set stop_on_prompt=true (and optional prompt_roi). The controller watches at 20Hz '
    'and releases WASD within ~30ms the instant a crisp keycap badge appears so you never overshoot!\n'
    '     * Near interactables (<3m) or on narrow ledges/stairs: use SHORT controlled steps (move_ms=300..650), keep the '
    'target centered, and NEVER press [Space]/[E] blindly before the actual keycap badge is visibly shown on screen.\n'
    '     * Once the exact keycap prompt IS visible on screen, tap ONLY that exact key once with move=[] (no simultaneous WASD).\n'
    '   - 3D OBSTACLE, FOOT-LEVEL CURB DETOUR & DROP-OFF DISCIPLINE:\n'
    '     * FOOT-LEVEL CONNECTIVITY CHECK: Before pressing straight "w" toward stairs, doorways, or ledges, trace from the '
    'character\'s FEET (bottom-center) to the lowest walkable entry! If a knee-high stone curb, stair sidewall, rubble shoulder, '
    'or furniture corner sits in front of the character\'s feet (or telemetry.foot_clearance.foot_curb_blocked=true), DO NOT '
    'walk straight "w" into it — emit ONE 3-segment nav_queue U-detour: 1) back out slightly (move=["s"], move_steps=1.0..1.5) '
    '-> 2) sidestep clear around the open end (move=["d"] or ["a"] toward foot_open_side, move_steps=2.0..3.0) -> 3) align & '
    'advance uphill (turn_deg + move=["w","shift"], move_steps=4..8) in a single round!\n'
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
    '     * On the VERY FIRST frame a Boss bar or aggressive enemy appears (or when approaching a known arena), configure:\n'
    '       (a) probe_rois with verified player_hp & boss_hp pixel Boxes (or pass probe_rois={} during pure exploration to clear stale combat probes),\n'
    '       (b) 60Hz LocalReflex rules for blue-flash parry (mouse_right) and red-flash dodge (shift) — optionally set active_when_bar_region to boss_hp/player_hp so reflexes stay silently armed during approach and instant-fire within 16ms on enemy entry,\n'
    '       (c) a priority-10 60Hz heal SubPolicy triggered by bar_below on player_hp (dodge + tap heal key) with return_when="actions_done" or duration_ms>=1400 so healing animations NEVER self-abort early,\n'
    '       (d) on_wait_stance="defensive" and review_after_sec=8..12 so think-gaps stay protected.\n'
    '     * Use opening_actions (one-shot lock-on mouse_middle / immediate heal if HP < 55%), repeating combos '
    '(repeat=true), and up to 6 probe_rois. Never put mouse_middle inside repeat=true actions.\n'
    '     * Never put gate_bar_below on a bar overlapping colored attack flashes, and never bind heal to luma_below on HUD bars.\n'
    '     * On death/respawn/cutscene/loading, NEVER return status="blocked" — dismiss/wait and keep progressing.\n'
    '2. route="fast_actor_live": ONLY for cursor/menu-driven in-game UI screens (3-6 steps), never 3D movement or combat.\n'
    '3. route="fast_actor_desktop": Regular Windows apps, launchers, browsers, or OS dialogs.\n'
    '\n'
    'Exact field placement: look_at, turn_deg, move_steps, approach_target, auto_avoid, replay_route, nav_queue, stop_on_prompt, on_prompt_key, on_combat_policy, scan_360, prompt_roi, memory_note, strategy_note, review_after_sec, '
    'probe_rois, on_wait_stance are ALL TOP-LEVEL fields (NEVER nest them inside policy!); inside policy use only move, move_ms<=4000, '
    'camera_dx, camera_dy, camera_ms, opening_actions, actions (duration_ms<=2500), repeat, reflexes, modes. Return '
    'status="completed" ONLY when the latest frame visibly proves the goal is achieved, citing concrete visual evidence in goal_evidence.'
)


def _downscale_jpeg_b64(b64_data: str, *, max_width: int = 640, quality: int = 65) -> tuple[str, int, int] | None:
    try:
        raw = base64.b64decode(b64_data)
        with Image.open(BytesIO(raw)) as img:
            w, h = img.size
            if w <= max_width or w <= 0 or h <= 0:
                return None
            nh = max(1, int(round(h * (max_width / float(w)))))
            buf = BytesIO()
            img.convert('RGB').resize((max_width, nh), Image.Resampling.BILINEAR).save(buf, format='JPEG', quality=quality)
            return base64.b64encode(buf.getvalue()).decode('ascii'), max_width, nh
    except Exception:
        return None


def _select_coach_images(
    keyframes: list[FlightKeyframe],
    telemetry_summary: dict[str, Any],
) -> list[tuple[str, str, str]]:
    """Use 1 compact 640x360 frame on normal nav rounds (-22% Coach latency); keep full keyframes on scans/combat/stuck."""
    valid_kfs = [kf for kf in keyframes if kf.b64_data]
    if not valid_kfs:
        return []
    is_scan = len(valid_kfs) >= 4 or any('scan' in str(kf.reason).lower() or str(kf.reason).startswith(('FRONT', 'RIGHT', 'BACK', 'LEFT')) for kf in valid_kfs)
    bars = telemetry_summary.get('bars') if isinstance(telemetry_summary, dict) else None
    in_combat = bool(telemetry_summary.get('danger_reason')) or (
        isinstance(bars, dict)
        and any(
            ('boss' in str(k).lower() or 'enemy' in str(k).lower())
            and isinstance(v, dict) and v.get('valid') and float(v.get('fill') or 0.0) >= 0.12
            for k, v in bars.items()
        )
    )
    is_stuck = bool(telemetry_summary.get('stuck')) if isinstance(telemetry_summary, dict) else False
    if is_scan or in_combat or is_stuck:
        return [
            (f'frame_{idx + 1} (t={kf.t_sec}s, reason={kf.reason}, {kf.width}x{kf.height})', kf.mime_type, kf.b64_data)
            for idx, kf in enumerate(valid_kfs)
        ]
    kf = valid_kfs[-1]
    compact = _downscale_jpeg_b64(kf.b64_data, max_width=640, quality=65)
    if compact is not None:
        b64, nw, nh = compact
        return [(f'frame_1 (t={kf.t_sec}s, reason={kf.reason}, {nw}x{nh})', 'image/jpeg', b64)]
    return [(f'frame_1 (t={kf.t_sec}s, reason={kf.reason}, {kf.width}x{kf.height})', kf.mime_type, kf.b64_data)]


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
        profile_block: str = '',
        persistent_brief: str = '',
        cancel: Any = None,
    ) -> ComplexPlan:
        # Place stable per-window profile and persistent playbook in the static prefix to maximize KV-cache hits
        # and ensure calibrated ROIs / rules are never forgotten on later rounds or after respawn.
        lines = [
            f'Goal: {goal}',
            f'Authorized game controls: {", ".join(controls)}',
        ]
        if profile_block:
            lines.append(profile_block)
        if persistent_brief:
            lines.append('Persistent task playbook (ALWAYS active across rounds):\n' + persistent_brief)
        lines.append(f'Round: {round_index}/{max_rounds} | Mode hint: {mode_hint} | Viewport: {viewport[0]}x{viewport[1]}')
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

        images = _select_coach_images(keyframes, telemetry_summary)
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
