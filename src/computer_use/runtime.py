import json
import threading
import uuid

from src.runtime_cancellation import CancellationRequested, cancel_source_from_agent
from .contracts import ComputerUseError
from .human_guard import HumanInputGuard, HumanOverrideInterrupt
from .service import ComputerUseService


_lock = threading.Lock()
_service = None
_guard = HumanInputGuard()

_MUTATING_METHODS = frozenset({
    'click', 'drag', 'scroll', 'move', 'press_key', 'type_text',
    'set_value', 'perform_secondary_action', 'act_sequence',
})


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


def dispatch(method, args, agent):
    try:
        if agent is None:
            raise ComputerUseError('Computer Use requires an owning agent session.')
        owner = owner_for_agent(agent)
        service = get_service()
        upstream_cancel = cancel_source_from_agent(agent)
        if method in _MUTATING_METHODS:
            with _guard.session(upstream_cancel) as (token, cancel):
                try:
                    result = service.call(method, owner, args, cancel)
                except CancellationRequested:
                    if token.is_triggered:
                        raise HumanOverrideInterrupt(token.reason or 'user_interrupt', token.detail)
                    raise
        else:
            result = service.call(method, owner, args, upstream_cancel)
        return json.dumps({'status': 'success', **result}, ensure_ascii=False)
    except HumanOverrideInterrupt as exc:
        return json.dumps({
            'status': 'interrupted_by_user',
            'interrupt_reason': exc.reason,
            'error': str(exc),
            'next': 'User took back desktop control. Pause and ask or wait for new direction.',
        }, ensure_ascii=False)
    except CancellationRequested as exc:
        return json.dumps({'status': 'stopped', 'error': str(exc), 'next': 'Read current window state before retrying.'})
    except ComputerUseError as exc:
        return json.dumps({'status': 'error', 'error': str(exc), 'next': 'Read current window state before retrying.'}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'status': 'exception', 'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False)
