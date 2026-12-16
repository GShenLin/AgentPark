"""Active FastDesktopActor session registry and tool entrypoint."""
from __future__ import annotations

import json
import threading
from typing import Any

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
from .gameplay import Gameplay, select_static_anchor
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


def dispatch_fast_task(
    *,
    goal: str,
    window_hint: str = '',
    max_steps: int | None = None,
    timeout_sec: int = 90,
    provider_id: str = '',
    model: str = '',
    background: bool = False,
    mode: str = 'drive',
    gameplay: dict | None = None,
    agent: Any = None,
) -> str:
    try:
        if agent is None:
            raise ComputerUseError('run_desktop_task requires an owning agent session.')
        if not isinstance(goal, str) or not goal.strip():
            raise ComputerUseError('goal must be a non-empty string.')
        if mode not in ('drive', 'background', 'guide'):
            raise ComputerUseError('mode must be one of drive, background, or guide.')
        if not isinstance(background, bool) or (background and current_tool_task() is None):
            raise ComputerUseError('Background control requires an agent-owned tool task and a boolean flag.')
        owner = owner_for_agent(agent)
        service = get_service()
        if isinstance(gameplay, dict) and gameplay.get('anchor') is None:
            _, ref = service.actor_reference(owner, gameplay, cancel_source_from_agent(agent))
            area = Box.model_validate(gameplay.get('area'))
            gameplay = dict(gameplay, anchor=select_static_anchor(ref, area).model_dump())
        scope = Gameplay.model_validate(gameplay) if gameplay is not None else None
        if scope and window_hint:
            raise ComputerUseError('Use the exact gameplay window without window_hint.')
        if scope and mode != 'drive':
            raise ComputerUseError('Gameplay requires drive mode.')
        cfg = FastActorConfig(
            provider_id=(provider_id or DEFAULT_FAST_PROVIDER).strip(),
            model=(model or DEFAULT_FAST_MODEL).strip(),
            max_steps=(None if scope and scope.live else 12) if max_steps is None else max(1, int(max_steps)),
            timeout_sec=max(10, int(timeout_sec)),
            mode=mode,
        )
        client = OpenAIResponsesFastVisionClient(cfg)
        actor = FastDesktopActor(service, client, config=cfg)
        run = ActiveDesktopRun(goal.strip())
        register_active_run(owner, run)
        try:
            if background:
                report_tool_progress({'state': 'controlling', 'steerable': True}, request_report=True)
            result = actor.run(
                owner=owner,
                goal=goal.strip(),
                window_hint=window_hint,
                upstream_cancel=cancel_source_from_agent(agent),
                interrupt_token=run.token,
                steering_queue=run.steering,
                **({'gameplay': scope} if scope else {}),
            )
        finally:
            unregister_active_run(owner, run)
        return json.dumps(result.to_tool_payload(), ensure_ascii=False)
    except ComputerUseError as exc:
        return json.dumps({'status': 'error', 'error': str(exc)}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'status': 'exception', 'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False)
