"""Event-driven local state-machine handoffs: 16ms pre-armed combat switch & instant interact keypress."""
from __future__ import annotations

import time
from typing import Any

from ..realtime.contracts import LivePolicy, TimedAction
from .visual_route import VisualRouteMemory


def is_combat_hud_present(
    frame_pixels: Any,
    *,
    flight: Any,
    stop_bar_rois: dict[str, Any] | None,
) -> bool:
    if frame_pixels is None or not stop_bar_rois:
        return False
    img_sz = getattr(flight, '_image_size', (960, 540)) if flight is not None else (960, 540)
    return VisualRouteMemory._any_bar_present(frame_pixels, stop_bar_rois, img_sz)


def trigger_combat_handoff_if_needed(
    task: Any,
    *,
    frame_pixels: Any,
    live_session: Any,
    flight: Any,
    stop_bar_rois: dict[str, Any] | None,
    armed_combat_policy: LivePolicy | None,
    hud_present_at_start: bool = False,
) -> tuple[bool, str]:
    """Rising-edge one-shot combat HUD handoff: only fires on absent->present transition and auto-disarms."""
    if hud_present_at_start or not is_combat_hud_present(frame_pixels, flight=flight, stop_bar_rois=stop_bar_rois):
        return False, ''
    if armed_combat_policy is not None:
        live_session.apply_policy(armed_combat_policy)
        with task.state_cond:
            task.armed_combat_policy = None  # one-shot disarm so Coach retains full control on next rounds
            task.active_mode = 'auto_combat_handoff'
            task.state_cond.notify_all()
        return True, 'auto_combat_handoff'
    live_session.apply_policy(LivePolicy(move=[], actions=[], repeat=False, keep_reflexes=True, keep_modes=True))
    return True, 'combat_hud_appeared'


def trigger_prompt_handoff(
    task: Any,
    *,
    live_session: Any,
    on_prompt_key: str | None,
) -> str:
    """Release movement on interact prompt; if on_prompt_key is pre-armed, tap it locally without a 5s Coach round."""
    live_session.apply_policy(LivePolicy(move=[], actions=[], repeat=False, keep_reflexes=True, keep_modes=True))
    key = str(on_prompt_key or '').strip().lower()
    if not key:
        return 'interact_prompt_detected'
    task.wake_event.wait(timeout=0.12)
    if task.stop_event.is_set() or task.wake_event.is_set():
        return 'interact_prompt_detected'
    live_session.apply_policy(
        LivePolicy(
            move=[],
            opening_actions=[TimedAction(control=key, at_ms=0, duration_ms=110)],
            actions=[],
            repeat=False,
            keep_reflexes=True,
            keep_modes=True,
        )
    )
    with task.state_cond:
        task.active_mode = f'auto_interact:{key}'
        task.state_cond.notify_all()
    deadline = time.monotonic() + 0.85
    while time.monotonic() < deadline and not task.stop_event.is_set() and not task.wake_event.is_set():
        task.wake_event.wait(timeout=0.05)
    return f'auto_interact:{key}'
