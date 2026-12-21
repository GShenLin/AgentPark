import json
import threading
import uuid

from src.runtime_cancellation import CancellationRequested, cancel_source_from_agent
from .contracts import ComputerUseError, RegionOriginError
from .human_guard import GUARD_ERROR_REASONS, HumanInputGuard, HumanOverrideInterrupt
from .service import ComputerUseService
from .session_hud import DirectDesktopSessionManager


_lock = threading.Lock()
_service = None
_guard = HumanInputGuard()
_direct_sessions = DirectDesktopSessionManager()

_MUTATING_METHODS = frozenset({
    'click', 'drag', 'scroll', 'move', 'press_key', 'type_text',
    'set_value', 'perform_secondary_action', 'act_sequence', 'launch_app', 'activate_window',
})
_HUD_DIRECT_METHODS = _MUTATING_METHODS | frozenset({'get_window_state', 'inspect_region'})


def get_service() -> ComputerUseService:
    global _service
    with _lock:
        if _service is None:
            from .windows_backend import WindowsBackend
            _service = ComputerUseService(WindowsBackend())
        return _service


def owner_for_agent(agent) -> str:
    with _lock:
        owner = getattr(agent, '_computer_use_owner', None)
        if owner is None:
            owner = uuid.uuid4().hex
            setattr(agent, '_computer_use_owner', owner)
        return owner


def suspend_direct_session(owner: str, *, keep_hud: bool = True) -> tuple[str | None, str]:
    return _direct_sessions.close(owner, keep_hud=keep_hud)


def close_agent_desktop_tasks(agent):
    owner = getattr(agent, '_computer_use_owner', None)
    if hasattr(agent, '_computer_use_live_memory'):
        delattr(agent, '_computer_use_live_memory')
    if owner:
        _direct_sessions.close(owner, keep_hud=False)
    if owner and _service is not None:
        from .fast_actor.runtime import stop_active_run
        stop_active_run(owner, reason='skill_deactivated', detail='Desktop skill was deactivated.')
        session = _service.realtime_for(owner)
        if session:
            session.token.trigger('skill_deactivated')
        _service.cues.forget(owner)
        watch = _service.watch_for(owner)
        if watch:
            watch.token.trigger('skill_deactivated')


def dispatch(method, args, agent):
    try:
        if agent is None:
            raise ComputerUseError('Computer Use requires an owning agent session.')
        owner = owner_for_agent(agent)
        service = get_service()
        upstream_cancel = cancel_source_from_agent(agent)
        if method in _HUD_DIRECT_METHODS:
            with _direct_sessions.call_scope(owner, method, upstream_cancel, service=service) as (token, cancel, monitor):
                if token is not None:
                    result = service.call(method, owner, args, cancel, monitor=monitor)
                elif method in _MUTATING_METHODS:
                    with _guard.session(upstream_cancel) as (ephemeral_token, ephemeral_cancel, ephemeral_monitor):
                        try:
                            result = service.call(method, owner, args, ephemeral_cancel, monitor=ephemeral_monitor)
                        except CancellationRequested:
                            ephemeral_token.raise_if_triggered()
                            raise
                        ephemeral_token.raise_if_triggered()
                else:
                    result = service.call(method, owner, args, upstream_cancel)
        else:
            result = service.call(method, owner, args, upstream_cancel)
        return json.dumps({'status': 'success', **result}, ensure_ascii=False)
    except HumanOverrideInterrupt as exc:
        if exc.reason in GUARD_ERROR_REASONS:
            return json.dumps({'status': 'error', 'interrupt_reason': exc.reason, 'error': str(exc)},
                              ensure_ascii=False)
        return json.dumps({
            'status': 'interrupted_by_user',
            'interrupt_reason': exc.reason,
            'error': str(exc),
            'next': 'User took back desktop control. Pause and ask or wait for new direction.',
        }, ensure_ascii=False)
    except CancellationRequested as exc:
        return json.dumps({'status': 'stopped', 'error': str(exc), 'next': 'Read current window state before retrying.'})
    except RegionOriginError as exc:
        return json.dumps({'status': 'error', 'error': str(exc), 'observation_consumed': False,
                           'next': 'Correct the crop origin on the same observation.'})
    except ComputerUseError as exc:
        return json.dumps({'status': 'error', 'error': str(exc), 'next': 'Read current window state before retrying.'}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'status': 'exception', 'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False)
