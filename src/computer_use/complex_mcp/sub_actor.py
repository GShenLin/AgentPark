"""Bounded FastDesktopActor sub-phase runner extracted from executor.py."""
from __future__ import annotations

import time
from typing import Any, Callable

from src.computer_use_settings import ComputerUseSettings
from ..fast_actor.loop import FastDesktopActor
from ..fast_actor.vision_client import OpenAIResponsesFastVisionClient
from ..human_guard import HumanInterruptToken
from .coach import resolve_actor_config
from .contracts import ComplexPlan
from .task_state import ComplexTask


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
