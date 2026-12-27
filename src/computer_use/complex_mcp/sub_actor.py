"""Bounded FastDesktopActor sub-phase runner extracted from executor.py."""
from __future__ import annotations

import time
from typing import Any, Callable

from src.computer_use_settings import ComputerUseSettings
from ..contracts import ComputerUseError
from ..fast_actor.loop import FastDesktopActor
from ..fast_actor.vision_client import OpenAIResponsesFastVisionClient
from ..human_guard import HumanInterruptToken
from ..mcp.recorder import AsyncMp4Recorder
from ..realtime.contracts import LivePolicy
from ..realtime.flight_recorder import FlightRecorder
from .coach import resolve_actor_config
from .contracts import ComplexPlan
from .live_hold import capture_window_frame_resilient
from .task_state import ComplexTask


def open_live_session(
    task: ComplexTask,
    *,
    target_win: dict[str, Any],
    cur_cfg: ComputerUseSettings,
    service: Any,
    owner: str,
    resolve_window: Callable[[str], dict[str, Any]],
    session_factory: Callable[..., Any],
    calibrator: Any,
    flight: FlightRecorder | None,
    recorder: AsyncMp4Recorder | None,
    cancel: Any,
) -> tuple[dict[str, Any], Any, FlightRecorder, AsyncMp4Recorder | None]:
    """Ensure target window is foreground and initialize LiveGameSession, FlightRecorder, and optional MP4 recorder."""
    if not target_win.get('is_foreground'):
        service.call('activate_window', owner, {'window': target_win}, cancel)
        target_win = resolve_window(str(target_win.get('title') or ''))
    for attempt in range(2):
        target_win, obs_state, b64, mime, size = capture_window_frame_resilient(
            service, owner, target_win, cur_cfg, resolve_window, cancel
        )
        try:
            target_win, obs = service.actor_reference(owner, obs_state, cancel)
            break
        except ComputerUseError:
            if attempt >= 1:
                raise
            target_win = resolve_window(str(target_win.get('title') or ''))
    enc_w = min(obs.image_width, cur_cfg.mcp.max_image_width)
    enc_h = max(1, int(round(obs.image_height * (enc_w / float(max(1, obs.image_width))))))
    if flight is None:
        flight = FlightRecorder(
            (enc_w, enc_h), window_sec=cur_cfg.complex.flight_recorder_sec,
            max_keyframes=cur_cfg.complex.max_keyframes_per_review,
            max_encode_width=cur_cfg.mcp.max_image_width, jpeg_quality=cur_cfg.mcp.jpeg_quality,
        )
    if task.record_path and recorder is None:
        recorder = AsyncMp4Recorder(task.record_path, fps=cur_cfg.mcp.default_record_fps, out_width=cur_cfg.mcp.default_record_width)

    def _on_frame(frame: Any) -> None:
        if recorder is not None:
            recorder.push_frame(frame)
        if flight is not None:
            flight.record_frame(frame)

    live_session = session_factory(
        service.backend, target_win, obs, frozenset(task.controls), cancel,
        on_frame=_on_frame, max_encode_width=cur_cfg.mcp.max_image_width, jpeg_quality=cur_cfg.mcp.jpeg_quality,
    )
    live_session.start()
    set_ruler = getattr(live_session, 'set_ruler_hfov_deg', None)
    if callable(set_ruler):
        set_ruler(calibrator.est_hfov_deg)
    if b64:
        with task.state_cond:
            task.latest_b64, task.latest_mime, task.latest_size = b64, mime, size
            task.state_cond.notify_all()
    return target_win, live_session, flight, recorder


def verify_plan_completion(
    task: ComplexTask,
    *,
    plan: ComplexPlan,
    goal_now: str,
    coach: Any,
    live_session: Any,
    last_seq: int,
    win: dict[str, Any],
    cur_cfg: ComputerUseSettings,
    service: Any,
    owner: str,
    resolve_window: Callable[[str], dict[str, Any]],
    cur_b64: str,
    cur_mime: str,
    cur_size: tuple[int, int],
    cancel: Any,
) -> tuple[bool, bool, int, dict[str, Any], str]:
    """Capture a fresh post-settle frame and run independent goal verification.

    Returns (stopped_early, achieved, next_last_seq, next_win, reason).
    """
    if live_session is not None:
        live_session.apply_policy(LivePolicy())
    if task.stop_event.wait(0.45):
        return True, False, last_seq, win, ''
    if live_session is not None:
        vview = live_session.wait_for_frame(after_seq=last_seq, timeout_sec=2.0)
        last_seq = vview.seq
        vb64, vmime, vsize = vview.b64_data, vview.mime_type, (vview.width, vview.height)
    else:
        win, _, vb64, vmime, vsize = capture_window_frame_resilient(
            service, owner, win, cur_cfg, resolve_window, cancel
        )
    with task.state_cond:
        if vb64:
            task.latest_b64, task.latest_mime, task.latest_size = vb64, vmime, vsize
    verify_imgs = [(f'verify_frame ({vsize[0]}x{vsize[1]})', vmime, vb64)] if vb64 else []
    if cur_b64 and cur_b64 != vb64:
        verify_imgs.insert(0, (f'claim_frame ({cur_size[0]}x{cur_size[1]})', cur_mime, cur_b64))
    check = coach.verify_goal(
        goal=goal_now,
        claim=f'{plan.diagnosis} ({plan.goal_evidence or ""})',
        images=verify_imgs,
        cancel=cancel,
    )
    return False, bool(check.achieved), last_seq, win, str(check.reason or '')


def run_fast_actor_subphase(
    task: ComplexTask,
    *,
    plan: ComplexPlan,
    service: Any,
    owner: str,
    cur_cfg: ComputerUseSettings,
    cancel: Any,
    actor_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute one Coach-supervised FastDesktopActor menu/desktop sub-phase."""
    sub_token = HumanInterruptToken()
    with task.lock:
        task.sub_token = sub_token
        task.active_mode = ''
    try:
        sub_cfg = resolve_actor_config(cur_cfg, steps=plan.fast_actor_steps or 6, mode_route=plan.route)
        sub_goal = (plan.fast_actor_goal or '').strip()
        # fast_actor_live uses window-scoped cursor+key UI actions (click/press_key), not a second LiveGameSession.
        sub_controls = None

        def _on_sub_frame(obs: dict[str, Any]) -> None:
            shots_ev = (obs or {}).get('screenshots') or []
            if not shots_ev:
                return
            ev_b64 = str(shots_ev[0].get('base64_image') or shots_ev[0].get('data') or '')
            if ev_b64:
                with task.state_cond:
                    task.latest_b64 = ev_b64
                    task.latest_mime = str(shots_ev[0].get('mime_type') or 'image/jpeg')
                    task.updated_at = time.monotonic()
                    task.state_cond.notify_all()

        if actor_runner is not None:
            sub_res = actor_runner(
                service=service,
                config=sub_cfg,
                owner=owner,
                goal=sub_goal,
                window_hint=task.window_title,
                controls=sub_controls,
                cancel=cancel,
                token=sub_token,
                steering=task.fast_steering,
            )
        else:
            actor = FastDesktopActor(service, OpenAIResponsesFastVisionClient(sub_cfg), config=sub_cfg)
            sub_res = actor.run(
                owner=owner,
                goal=sub_goal,
                window_hint=task.window_title,
                controls=sub_controls,
                upstream_cancel=cancel,
                interrupt_token=sub_token,
                steering_queue=task.fast_steering,
                on_frame_event=_on_sub_frame,
            )
        result = {
            'route': plan.route,
            'status': sub_res.status,
            'summary': sub_res.summary,
            'steps_executed': sub_res.steps_executed,
        }
        shots = (sub_res.final_observation or {}).get('screenshots') or []
        if shots:
            sb64 = str(shots[0].get('base64_image') or shots[0].get('data') or '')
            if sb64:
                with task.state_cond:
                    task.latest_b64 = sb64
                    task.latest_mime = str(shots[0].get('mime_type') or 'image/jpeg')
                    task.state_cond.notify_all()
        return result
    finally:
        with task.lock:
            task.sub_token = None
