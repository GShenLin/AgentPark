"""MCP tool dispatcher and lifecycle manager for Computer Use Complex Mode tasks."""
from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any, Callable
import uuid

from src.computer_use_settings import ComputerUseComplexSettings, ComputerUseSettings, load_computer_use_settings
from src.workspace_settings import get_workspace_root
from ..contracts import ComputerUseError
from ..fast_actor.live_runner import resolve_live_controls
from ..realtime.contracts import LIVE_ALL_CONTROLS
from ..realtime.session import LiveGameSession
from ..runtime import get_service
from .coach import CoachClient
from .executor import execute_complex_task
from .task_state import ComplexTask, image_result, snapshot_task, text_result
from .window_profile import WindowProfileStore

_SAFE_LIVE_CONTROLS: frozenset[str] = frozenset(c for c in LIVE_ALL_CONTROLS if c not in ('esc', 'tab'))


class ComplexTaskRunner:
    """Manages autonomous Complex Mode tasks with idempotent upsert start and clean shutdown."""

    def __init__(
        self,
        *,
        service: Any | None = None,
        settings_loader: Callable[[], ComputerUseSettings] = load_computer_use_settings,
        session_factory: Callable[..., Any] | None = None,
        coach_factory: Callable[[ComputerUseSettings], Any] | None = None,
        actor_runner: Callable[..., Any] | None = None,
        owner: str = '',
    ) -> None:
        self._service = service
        self._settings_loader = settings_loader
        self._session_factory = session_factory or LiveGameSession
        self._coach_factory = coach_factory or CoachClient
        self._actor_runner = actor_runner
        self._owner = owner or f'cu-complex-{uuid.uuid4().hex[:8]}'
        self._lock = threading.Lock()
        self._tasks: dict[str, ComplexTask] = {}
        self._active_task_id: str = ''

    def settings(self) -> ComputerUseSettings:
        return self._settings_loader()

    def complex_settings(self) -> ComputerUseComplexSettings:
        return self.settings().complex

    def _svc(self) -> Any:
        if self._service is None:
            self._service = get_service()
        return self._service

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == 'cu_complex_start':
            return self._tool_start(arguments)
        if name == 'cu_complex_status':
            return self._tool_status(arguments)
        if name == 'cu_complex_stop':
            return self._tool_stop(arguments)
        raise KeyError(f'Unknown Computer Use Complex MCP tool: {name}')

    def close_all(self) -> None:
        with self._lock:
            tasks = list(self._tasks.values())
        for task in tasks:
            self._stop_task_sync(task)

    def _resolve_window(self, window_hint: str) -> dict[str, Any]:
        windows = self._svc().call('list_windows', self._owner, {}, None)['windows']
        if not windows:
            raise ComputerUseError('No visible desktop windows found.')
        hint = str(window_hint or '').strip().lower()
        if hint:
            for win in windows:
                title = str(win.get('title') or '').lower()
                app = str(win.get('app') or '').lower()
                if hint in title or hint in app:
                    return win
            raise ComputerUseError(f'No visible window matched window_hint={window_hint!r}.')
        for win in windows:
            if win.get('is_foreground'):
                return win
        return windows[0]

    def _allowed_controls(self, requested: Any, cfg: ComputerUseSettings) -> tuple[str, ...]:
        base = frozenset(LIVE_ALL_CONTROLS) if cfg.mcp.allowed_controls == 'all' else _SAFE_LIVE_CONTROLS
        if requested is None:
            return tuple(c for c in LIVE_ALL_CONTROLS if c in base)
        resolved = resolve_live_controls(requested)
        disallowed = sorted(set(resolved) - base)
        if disallowed:
            raise ComputerUseError(
                f'Controls {disallowed} are blocked by Settings -> Computer Use (mcp.allowed_controls={cfg.mcp.allowed_controls!r}).'
            )
        return resolved

    def _tool_start(self, args: dict[str, Any]) -> dict[str, Any]:
        goal = str(args.get('goal') or '').strip()
        if not goal:
            raise ComputerUseError('cu_complex_start requires a non-empty goal.')
        window_hint = str(args.get('window_hint') or '').strip()
        hint = str(args.get('hint') or '').strip()
        playbook = str(args.get('playbook') or '').strip()
        profile_arg = args.get('profile') if isinstance(args.get('profile'), dict) else None
        mode_hint = str(args.get('mode') or 'auto').strip() or 'auto'
        restart = bool(args.get('restart', False))
        req_task_id = str(args.get('task_id') or '').strip()

        cfg = self.settings()
        win = self._resolve_window(window_hint)
        controls = self._allowed_controls(args.get('controls'), cfg)
        if profile_arg:
            WindowProfileStore(str(win.get('title') or win.get('id') or '')).merge_profile(
                controls_map=profile_arg.get('controls_map') if isinstance(profile_arg.get('controls_map'), dict) else None,
                hud_rois=profile_arg.get('hud_rois') if isinstance(profile_arg.get('hud_rois'), dict) else None,
                notes=profile_arg.get('notes') if isinstance(profile_arg.get('notes'), list) else None,
            )

        with self._lock:
            existing = self._tasks.get(req_task_id) if req_task_id else self._tasks.get(self._active_task_id)

        if (
            not restart
            and existing is not None
            and existing.state == 'running'
            and (req_task_id == existing.task_id or existing.window_id == win.get('id'))
        ):
            with existing.state_cond:
                goal_changed = goal != existing.goal
                note_parts: list[str] = []
                if goal_changed:
                    note_parts.append(f'Updated goal: {goal}')
                    existing.goal = goal
                if playbook:
                    existing.persistent_brief = playbook[:2400]
                    note_parts.append('Updated persistent playbook.')
                if hint:
                    note_parts.append(f'Correction hint: {hint}')
                if not note_parts:
                    note_parts.append(f'Re-confirmed goal: {goal}')
                joined = ' | '.join(note_parts)
                # Queue fresh tactical hint for ONE-SHOT consumption on the next round and clear stale
                # landmark notes when operator corrects course so prior visual hallucinations cannot persist.
                if hint or goal_changed:
                    existing.pending_hints = [joined]
                    existing.landmark_notes.clear()
                    existing.fast_steering.drain()
                else:
                    existing.pending_hints.append(joined)
                existing.controls = controls
                existing.revision += 1
                existing.max_rounds = max(existing.max_rounds, existing.round + max(4, cfg.complex.max_rounds // 2))
                existing.updated_at = time.monotonic()
                existing.fast_steering.push(joined)
                if existing.sub_token is not None:
                    existing.sub_token.trigger('retargeted', 'Operator updated Complex Mode goal/hint.')
                existing.wake_event.set()
                existing.state_cond.notify_all()
            payload, b64, mime = snapshot_task(existing, action='updated')
            return image_result(payload, b64, mime) if b64 else text_result(payload)

        # Seamlessly resume a task that stopped at max_rounds when restart=False, preserving playbook & memory.
        if (
            not restart
            and existing is not None
            and existing.state == 'stopped'
            and (req_task_id == existing.task_id or existing.window_id == win.get('id'))
            and (existing.thread is None or not existing.thread.is_alive())
        ):
            with existing.state_cond:
                existing.goal = goal
                if playbook:
                    existing.persistent_brief = playbook[:2400]
                elif hint and not existing.persistent_brief:
                    existing.persistent_brief = hint[:2400]
                if hint:
                    existing.pending_hints = [f'Resume hint: {hint}']
                existing.controls = controls
                existing.stop_event.clear()
                existing.wake_event.clear()
                existing.state = 'running'
                existing.revision += 1
                existing.max_rounds = existing.round + cfg.complex.max_rounds
                existing.updated_at = time.monotonic()
                existing.diagnosis = 'Resuming Complex Mode task with preserved memory.'
                existing.state_cond.notify_all()
            thread = threading.Thread(
                target=execute_complex_task,
                args=(existing,),
                kwargs={
                    'service': self._svc(),
                    'owner': self._owner,
                    'resolve_window': self._resolve_window,
                    'settings_loader': self._settings_loader,
                    'session_factory': self._session_factory,
                    'coach_factory': self._coach_factory,
                    'actor_runner': self._actor_runner,
                },
                name=f'cu-complex-{existing.task_id}',
                daemon=True,
            )
            existing.thread = thread
            thread.start()
            with existing.state_cond:
                existing.state_cond.wait_for(lambda: bool(existing.latest_b64) or existing.state != 'running', timeout=0.35)
            payload, b64, mime = snapshot_task(existing, action='resumed')
            return image_result(payload, b64, mime) if b64 else text_result(payload)

        if existing is not None and existing.state == 'running':
            self._stop_task_sync(existing)

        task_id = f'cx-{uuid.uuid4().hex[:8]}'
        record_path = str(args.get('record_path') or '').strip()
        if not record_path and cfg.complex.auto_record_video:
            rec_dir = Path(get_workspace_root()) / '.agentpark' / 'recordings'
            record_path = str(rec_dir / f'cu_complex_{task_id}.mp4')

        task = ComplexTask(
            task_id=task_id,
            window=dict(win),
            goal=goal,
            mode_hint=mode_hint,
            controls=controls,
            record_path=record_path,
            max_rounds=cfg.complex.max_rounds,
            persistent_brief=playbook[:2400] if playbook else '',
            pending_hints=[f'Initial hint: {hint}'] if hint else [],
        )
        with self._lock:
            self._tasks[task_id] = task
            self._active_task_id = task_id

        thread = threading.Thread(
            target=execute_complex_task,
            args=(task,),
            kwargs={
                'service': self._svc(),
                'owner': self._owner,
                'resolve_window': self._resolve_window,
                'settings_loader': self._settings_loader,
                'session_factory': self._session_factory,
                'coach_factory': self._coach_factory,
                'actor_runner': self._actor_runner,
            },
            name=f'cu-complex-{task_id}',
            daemon=True,
        )
        task.thread = thread
        thread.start()

        with task.state_cond:
            task.state_cond.wait_for(
                lambda: task.round > 0 or bool(task.latest_b64) or task.state != 'running',
                timeout=0.35,
            )
        payload, b64, mime = snapshot_task(task, action='started')
        return image_result(payload, b64, mime) if b64 else text_result(payload)

    def _tool_status(self, args: dict[str, Any]) -> dict[str, Any]:
        task = self._get_task(str(args.get('task_id') or '').strip())
        include_image = bool(args.get('include_image', True))
        wait_sec = max(0.0, min(25.0, float(args.get('wait_sec') or 0.0)))
        if wait_sec > 0.0 and task.state == 'running':
            with task.state_cond:
                start_round = task.round
                start_rev = task.revision
                task.state_cond.wait_for(
                    lambda: task.state != 'running' or task.round != start_round or task.revision != start_rev,
                    timeout=wait_sec,
                )
        payload, b64, mime = snapshot_task(task)
        return image_result(payload, b64, mime) if (include_image and b64) else text_result(payload)

    def _tool_stop(self, args: dict[str, Any]) -> dict[str, Any]:
        req_id = str(args.get('task_id') or '').strip()
        if req_id:
            task = self._get_task(req_id)
            self._stop_task_sync(task)
            payload, _, _ = snapshot_task(task, action='stopped')
            return text_result(payload)
        with self._lock:
            active = self._tasks.get(self._active_task_id)
            running = [t for t in self._tasks.values() if t.state == 'running']
        for item in running:
            self._stop_task_sync(item)
        if active is not None:
            payload, _, _ = snapshot_task(active, action='stopped')
            return text_result(payload)
        return text_result({'stopped': True, 'message': 'No active Complex Mode task.'})

    def _get_task(self, req_id: str) -> ComplexTask:
        with self._lock:
            tid = req_id or self._active_task_id
            task = self._tasks.get(tid)
        if task is None:
            raise ComputerUseError('No Complex Mode task found. Start one with cu_complex_start.')
        return task

    def _stop_task_sync(self, task: ComplexTask) -> None:
        task.stop_event.set()
        task.wake_event.set()
        with task.state_cond:
            if task.sub_token is not None:
                task.sub_token.trigger('stopped', 'Stopped via cu_complex_stop.')
            task.state_cond.notify_all()
        thread = task.thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=8.0)
