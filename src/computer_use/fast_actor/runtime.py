"""Active FastDesktopActor session registry and tool entrypoint."""
from __future__ import annotations

import json
import threading
from typing import Any, Literal

from src.computer_use_settings import load_computer_use_settings
from src.config_loader import ConfigLoader
from src.runtime_cancellation import cancel_source_from_agent
from src.tool_contracts import current_tool_task, report_tool_progress
from ..contracts import ComputerUseError
from ..human_guard import HumanInterruptToken
from ..realtime.contracts import LiveControl
from ..runtime import get_service, owner_for_agent, suspend_direct_session
from .contracts import DEFAULT_FAST_MODEL, DEFAULT_FAST_PROVIDER, FastActorConfig, SteeringQueue
from .loop import FastDesktopActor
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
    controls: Literal['all'] | list[LiveControl] | None = None,
    window_hint: str = '',
    max_steps: int | None = None,
    provider_id: str = '',
    model: str = '',
    mode: str = 'drive',
    scope: str = 'desktop',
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

        settings = load_computer_use_settings()
        eff_provider = provider_id.strip() or settings.provider_id.strip()
        eff_model = model.strip() or settings.model.strip()
        if not eff_provider or not eff_model:
            auto_p, auto_m = resolve_default_fast_vision()
            eff_provider = eff_provider or auto_p
            eff_model = eff_model or auto_m

        is_live = controls is not None
        effective_scope = 'window' if (mode == 'background' or is_live) else scope
        cfg = FastActorConfig(
            provider_id=eff_provider,
            model=eff_model,
            reasoning_effort=settings.reasoning_effort,
            max_steps=(settings.game_steps if is_live else settings.desktop_steps)
            if max_steps is None else max(1, int(max_steps)),
            enable_hud=settings.enable_hud,
            use_websocket=settings.use_websocket,
            stream_steps=settings.stream_steps,
            mode=mode,  # type: ignore[arg-type]
            scope=effective_scope,  # type: ignore[arg-type]
            live_review_interval_ms=settings.live_review_interval_ms,
        )

        owner = owner_for_agent(agent)
        service = get_service()
        cancel = cancel_source_from_agent(agent)
        client = OpenAIResponsesFastVisionClient(cfg)
        actor = FastDesktopActor(service, client, config=cfg)

        run = ActiveDesktopRun(goal.strip())
        prior_stop, prior_detail, release_handed_off_hud = suspend_direct_session(
            owner, keep_hud=cfg.enable_hud
        )
        if prior_stop:
            run.token.trigger(prior_stop, prior_detail)

        register_active_run(owner, run)
        try:
            report_tool_progress({'state': 'controlling', 'steerable': True}, request_report=True)
            result = actor.run(
                owner=owner,
                goal=goal.strip(),
                window_hint=window_hint,
                controls=controls,
                upstream_cancel=cancel,
                interrupt_token=run.token,
                steering_queue=run.steering,
            )
        finally:
            unregister_active_run(owner, run)
            release_handed_off_hud()

        payload: dict[str, Any] = {
            'status': 'success' if result.status == 'completed' else result.status,
            'actor_status': result.status,
            'summary': result.summary,
            'steps_executed': result.steps_executed,
            'llm_turns': result.llm_turns,
            'elapsed_ms': result.elapsed_ms,
            'trace': result.trace[-12:],
            'model': {'provider_id': cfg.provider_id, 'model': cfg.model},
        }
        if result.interrupt_reason:
            payload['interrupt_reason'] = result.interrupt_reason
        if result.confirmation_reason:
            payload['confirmation_reason'] = result.confirmation_reason
        if result.live_stats:
            payload['live'] = result.live_stats
        if result.final_observation:
            if 'screenshots' in result.final_observation:
                payload['screenshots'] = result.final_observation['screenshots']
            if 'window' in result.final_observation:
                payload['window'] = result.final_observation['window']
            if 'observation_id' in result.final_observation:
                payload['observation_id'] = result.final_observation['observation_id']
        return json.dumps(payload, ensure_ascii=False)
    except ComputerUseError as exc:
        return json.dumps({'status': 'error', 'error': str(exc)}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'status': 'error', 'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False)
