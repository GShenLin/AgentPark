"""Active FastDesktopActor session registry and tool entrypoint."""
from __future__ import annotations

import json
import threading
from typing import Any

from src.config_loader import ConfigLoader
from src.runtime_cancellation import cancel_source_from_agent
from src.tool_contracts import current_tool_task, report_tool_progress
from ..contracts import ComputerUseError
from ..human_guard import HumanInterruptToken
from ..runtime import get_service, owner_for_agent
from .contracts import (
    DEFAULT_FAST_MODEL,
    DEFAULT_FAST_PROVIDER,
    FastActorConfig,
    SteeringQueue,
)
from .loop import FastDesktopActor
from .gameplay import Gameplay, select_live_area, select_static_anchor
from .prompt import _match_window
from ..realtime.policy import Box
from .vision_client import OpenAIResponsesFastVisionClient


class ActiveDesktopRun:
    def __init__(self, goal: str) -> None:
        self.goal = goal
        self.token = HumanInterruptToken()
        self.steering = SteeringQueue()
        self.task_id = getattr(current_tool_task(), 'task_id', None)


_registry_lock = threading.Lock()
_active_runs: dict[str, ActiveDesktopRun] = {}


def register_active_run(key: str, run: ActiveDesktopRun) -> None:
    with _registry_lock:
        previous = _active_runs.get(key)
        if previous is not None:
            previous.token.trigger('replaced_by_new_task', 'Replaced by a newer desktop operation.')
        _active_runs[key] = run


def unregister_active_run(key: str, run: ActiveDesktopRun) -> None:
    with _registry_lock:
        if _active_runs.get(key) is run:
            del _active_runs[key]


def steer_active_run(key: str, instruction: str, *, task_id: str | None = None) -> bool:
    with _registry_lock:
        run = _active_runs.get(key)
        if run is None or run.token.is_triggered or (task_id is not None and task_id != run.task_id):
            return False
        run.steering.push(instruction)
        return True


def stop_active_run(key: str, reason: str = 'voice_stop', detail: str = 'Stopped by user command.') -> bool:
    with _registry_lock:
        run = _active_runs.get(key)
    if run is None:
        return False
    return run.token.trigger(reason, detail)


def _resolve_gameplay(
    *,
    service,
    owner: str,
    cancel,
    window_hint: str,
    gameplay: dict | None,
    controls: list[str] | None,
    observation_id: str | None,
    area: dict | None,
    anchor: dict | None,
    status_region: dict | None,
) -> tuple[Gameplay | None, str]:
    """Resolve an explicit or one-step live gameplay scope. Returns (scope, remaining_window_hint)."""
    if gameplay is not None and controls is not None:
        raise ComputerUseError('Supply either controls or gameplay, not both.')
    if gameplay is None and controls is None:
        return None, window_hint

    raw = dict(gameplay) if gameplay is not None else {
        'observation_id': observation_id,
        'area': area,
        'anchor': anchor,
        'controls': controls,
        'continuous': True,
        'status_region': status_region,
    }
    if raw.get('observation_id') and gameplay is None:
        # Top-level controls=[...] shortcut tolerates stale/non-foreground observation_id or co-passed window_hint
        # by gracefully refreshing the target window instead of aborting on startup.
        try:
            service.actor_reference(owner, raw, cancel)
            window_hint = ''
        except ComputerUseError:
            raw['observation_id'] = None

    if not raw.get('observation_id'):
        windows = service.call('list_windows', owner, {}, cancel)['windows']
        target = _match_window(windows, window_hint)
        if target is None:
            raise ComputerUseError(
                f'No visible window matched {window_hint!r}.' if window_hint else 'No foreground target window found.'
            )
        activated = False
        if not target.get('is_foreground'):
            service.call('activate_window', owner, {'window': target}, cancel)
            target = dict(target, is_foreground=True)
            activated = True
        state = service.call(
            'get_window_state',
            owner,
            {
                'window': target,
                'include_screenshot': True,
                'capture_mode': 'window',
                'include_related': False,
                'settle_mode': 'fixed' if activated else 'none',
                'settle_ms': 80 if activated else 0,
                'image_profile': 'fast',
            },
            cancel,
        )
        raw['observation_id'] = state['observation_id']
        window_hint = ''
    elif window_hint:
        raise ComputerUseError('Use the exact gameplay observation_id without window_hint.')

    _, ref = service.actor_reference(owner, raw, cancel)
    if raw.get('area') is None:
        raw['area'] = select_live_area(ref).model_dump()
    # Live continuous mode uses HWND-locked WGC + 125Hz native focus/bounds verification when anchor is omitted,
    # avoiding brittle guesses on fullscreen 3D scenes where top pixels are moving sky/walls.
    if raw.get('anchor') is None and raw.get('continuous') is False:
        area_box = Box.model_validate(raw['area'])
        raw['anchor'] = select_static_anchor(ref, area_box).model_dump()
    return Gameplay.model_validate(raw), window_hint


def resolve_default_fast_vision() -> tuple[str, str]:
    """Select the lowest-latency configured vision provider/model when caller omits overrides."""
    try:
        providers = ConfigLoader().get_all_providers()
    except Exception:
        return DEFAULT_FAST_PROVIDER, DEFAULT_FAST_MODEL
    if isinstance(providers, dict):
        for pid, cfg in providers.items():
            if not isinstance(cfg, dict):
                continue
            if str(cfg.get('type') or cfg.get('provider') or '').strip().lower() != 'deepseek':
                continue
            models = cfg.get('models') if isinstance(cfg.get('models'), (list, tuple)) else ()
            if cfg.get('model') == 'deepseek-flash' or 'deepseek-flash' in models:
                return str(pid), 'deepseek-flash'
    return DEFAULT_FAST_PROVIDER, DEFAULT_FAST_MODEL


def dispatch_fast_task(
    *,
    goal: str,
    controls: list[str] | None = None,
    window_hint: str = '',
    observation_id: str | None = None,
    area: dict | None = None,
    anchor: dict | None = None,
    status_region: dict | None = None,
    max_steps: int | None = None,
    timeout_sec: int = 120,
    provider_id: str = '',
    model: str = '',
    mode: str = 'drive',
    scope: str = 'desktop',
    gameplay: dict | None = None,
    agent: Any = None,
) -> str:
    try:
        if agent is None:
            raise ComputerUseError('start_desktop_task requires an owning agent session.')
        if not isinstance(goal, str) or not goal.strip():
            raise ComputerUseError('goal must be a non-empty string.')
        if mode not in ('drive', 'background', 'guide'):
            raise ComputerUseError('mode must be one of drive, background, or guide.')
        if scope not in ('desktop', 'window'):
            raise ComputerUseError('scope must be desktop or window.')
        if current_tool_task() is None:
            raise ComputerUseError('start_desktop_task requires an agent-owned background tool task.')
        owner = owner_for_agent(agent)
        service = get_service()
        cancel = cancel_source_from_agent(agent)
        gameplay_scope, remaining_hint = _resolve_gameplay(
            service=service,
            owner=owner,
            cancel=cancel,
            window_hint=window_hint,
            gameplay=gameplay,
            controls=controls,
            observation_id=observation_id,
            area=area,
            anchor=anchor,
            status_region=status_region,
        )
        if gameplay_scope and mode != 'drive':
            raise ComputerUseError('Gameplay controls require drive mode.')
        effective_scope = 'window' if (mode == 'background' or gameplay_scope is not None) else scope
        resolved_provider, resolved_model = (
            resolve_default_fast_vision() if not provider_id.strip() and not model.strip()
            else ((provider_id or DEFAULT_FAST_PROVIDER).strip(), (model or DEFAULT_FAST_MODEL).strip())
        )
        cfg = FastActorConfig(
            provider_id=resolved_provider,
            model=resolved_model,
            max_steps=(None if gameplay_scope and gameplay_scope.live else 12) if max_steps is None else max(1, int(max_steps)),
            timeout_sec=max(10, int(timeout_sec)),
            mode=mode,
            scope=effective_scope,
        )
        client = OpenAIResponsesFastVisionClient(cfg)
        actor = FastDesktopActor(service, client, config=cfg)
        run = ActiveDesktopRun(goal.strip())
        register_active_run(owner, run)
        try:
            report_tool_progress({'state': 'controlling', 'steerable': True}, request_report=True)
            result = actor.run(
                owner=owner,
                goal=goal.strip(),
                window_hint=remaining_hint,
                upstream_cancel=cancel,
                interrupt_token=run.token,
                steering_queue=run.steering,
                **({'gameplay': gameplay_scope} if gameplay_scope else {}),
            )
        finally:
            unregister_active_run(owner, run)
        return json.dumps(result.to_tool_payload(), ensure_ascii=False)
    except ComputerUseError as exc:
        return json.dumps({'status': 'error', 'error': str(exc)}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'status': 'exception', 'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False)
