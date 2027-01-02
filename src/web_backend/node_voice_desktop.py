"""Voice-driven desktop control bridge: FastDesktopActor + live steering + adaptive frame watch."""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import threading
import uuid
from typing import Any, Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.computer_use.fast_actor import (
    DEFAULT_FAST_MODEL,
    DEFAULT_FAST_PROVIDER,
    FastActorConfig,
    FastDesktopActor,
    OpenAIResponsesFastVisionClient,
)
from src.computer_use.fast_actor.runtime import (
    ActiveDesktopRun,
    register_active_run,
    steer_active_run,
    stop_active_run,
    unregister_active_run,
)
from src.computer_use.runtime import get_service
from src.desktop_capture.adaptive_pusher import AdaptiveFramePusher, grab_windows_display_with_luma
from src.desktop_capture.contracts import CaptureRequest
from src.providers.openai_realtime_screen import DataChannelVoiceScreen
from .request_access import has_owner_access

LOGGER = logging.getLogger(__name__)


class VoiceDesktopCommand(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    action: Literal['operate', 'steer', 'stop', 'watch_start', 'watch_stop', 'status', 'pull_frame']
    goal: str = Field(default='', max_length=1000)
    window_hint: str = Field(default='', max_length=200)
    instruction: str = Field(default='', max_length=500)
    display_id: str = Field(default='', max_length=100)
    max_steps: int = Field(default=12, ge=1, le=25)


@dataclass
class VoiceDesktopOperationState:
    operation_id: str
    goal: str
    status: str = 'running'
    summary: str = ''
    steps_executed: int = 0
    llm_turns: int = 0
    interrupt_reason: str | None = None
    confirmation_reason: str | None = None
    trace: list[str] = field(default_factory=list)


class VoiceDesktopControl:
    """Coordinate non-blocking FastDesktopActor runs and adaptive screen sync per VoiceLease."""

    def __init__(self, voice, *, actor_factory=None) -> None:
        self.voice = voice
        self._actor_factory = actor_factory
        self._lock = threading.RLock()
        self._operations: dict[str, VoiceDesktopOperationState] = {}
        self._pushers: dict[str, AdaptiveFramePusher] = {}

    def _lease_key(self, session_id: str) -> str:
        return f'voice:{session_id}'

    def close_session(self, session_id: str) -> None:
        key = self._lease_key(session_id)
        stop_active_run(key, reason='voice_closed', detail='Voice call ended.')
        with self._lock:
            pusher = self._pushers.pop(session_id, None)
            self._operations.pop(session_id, None)
        if pusher is not None:
            pusher.stop()

    def _require_owner(self, request: Request) -> None:
        if not has_owner_access(request):
            raise HTTPException(403, '语音桌面控制仅对设备所有者开放。')
        if request.headers.get('sec-fetch-site') == 'cross-site':
            raise HTTPException(403, '不允许跨站调用语音桌面控制。')

    def status(self, node_id: str, session_id: str, request: Request, graph_id: str = 'default'):
        self._require_owner(request)
        graph_id = self.voice.core.graph_runtime._sanitize_graph_id(graph_id)
        with self.voice._lock:
            self.voice._lease(session_id, node_id, graph_id, request)
        return self._snapshot(session_id)

    def apply(
        self,
        node_id: str,
        session_id: str,
        payload: VoiceDesktopCommand,
        request: Request,
        graph_id: str = 'default',
    ):
        self._require_owner(request)
        graph_id = self.voice.core.graph_runtime._sanitize_graph_id(graph_id)
        with self.voice._lock:
            lease = self.voice._lease(session_id, node_id, graph_id, request)
            if lease.finished is not None:
                raise HTTPException(409, '通话已结束，无法执行桌面控制。')

        if payload.action == 'status':
            return self._snapshot(session_id)
        if payload.action == 'stop':
            stopped = stop_active_run(self._lease_key(session_id), reason='voice_stop', detail='Stopped by voice user.')
            return {'ok': True, 'stopped': stopped, 'notice': '已停止桌面操作。' if stopped else '当前没有正在运行的桌面操作。', **self._snapshot(session_id)}
        if payload.action == 'steer':
            if not payload.instruction.strip():
                raise HTTPException(400, '转向纠偏需要提供非空 instruction。')
            steered = steer_active_run(self._lease_key(session_id), payload.instruction.strip())
            return {'ok': True, 'steered': steered, 'notice': '已将新方向注入正在执行的桌面任务。' if steered else '当前没有正在运行的桌面操作，可直接发起新任务。', **self._snapshot(session_id)}
        if payload.action == 'pull_frame':
            frame = None
            if lease.call is not None and isinstance(lease.call.screen, DataChannelVoiceScreen):
                frame = lease.call.screen.pop_latest()
            return {'ok': True, 'frame': frame, **self._snapshot(session_id)}
        if payload.action == 'watch_stop':
            with self._lock:
                pusher = self._pushers.pop(session_id, None)
            if pusher is not None:
                pusher.stop()
            if lease.call is not None and isinstance(lease.call.screen, DataChannelVoiceScreen):
                lease.call.screen.clear_pending()
            return {'ok': True, 'watching': False, 'notice': '已关闭实时看屏同步。', **self._snapshot(session_id)}
        if payload.action == 'watch_start':
            return self._start_watch(node_id, session_id, graph_id, lease, payload.display_id)
        if payload.action == 'operate':
            if not payload.goal.strip():
                raise HTTPException(400, '桌面操作需要提供非空 goal。')
            return self._start_operation(session_id, lease, payload)
        raise HTTPException(400, f'Unsupported desktop action: {payload.action}')

    def _start_watch(self, node_id: str, session_id: str, graph_id: str, lease, display_id: str):
        if lease.call is None or lease.call.screen is None:
            raise HTTPException(409, '当前语音会话不支持屏幕画面推送。')
        target = self.voice.capture.target(node_id, graph_id)
        catalog = self.voice.capture.capture(target, CaptureRequest(action='displays'))
        selected = next((d for d in catalog.displays if d.id == display_id), None) if display_id else next(
            (d for d in catalog.displays if d.primary), None,
        )
        if selected is None:
            raise HTTPException(400, '未找到指定显示器或主显示器。')

        generation = lease.visual_generation

        def current() -> bool:
            return lease.finished is None and lease.visual_generation == generation

        def publish(frame):
            with lease.visual_lock:
                return lease.call.screen.publish(session_id, frame, current)

        pusher = AdaptiveFramePusher(
            grab_frame=lambda: grab_windows_display_with_luma(selected.id, max_chars=120_000),
            publish_frame=publish,
            is_alive=current,
        )
        with self._lock:
            old = self._pushers.pop(session_id, None)
            self._pushers[session_id] = pusher
        if old is not None:
            old.stop()
        pusher.start()
        return {
            'ok': True, 'watching': True, 'display_id': selected.id,
            'delivery_channel': getattr(lease.call.screen, 'delivery_mode', 'server'),
            'notice': '已开启变化驱动实时看屏。', **self._snapshot(session_id),
        }

    def _start_operation(self, session_id: str, lease, payload: VoiceDesktopCommand):
        key = self._lease_key(session_id)
        op_id = 'desk_' + uuid.uuid4().hex[:16]
        state = VoiceDesktopOperationState(operation_id=op_id, goal=payload.goal.strip(), status='running')
        run = ActiveDesktopRun(payload.goal.strip())
        register_active_run(key, run)
        with self._lock:
            self._operations[session_id] = state

        cfg = FastActorConfig(
            provider_id=DEFAULT_FAST_PROVIDER,
            model=DEFAULT_FAST_MODEL,
            max_steps=payload.max_steps,
        )

        def on_frame_event(_obs):
            with self._lock:
                pusher = self._pushers.get(session_id)
            if pusher is not None:
                pusher.trigger_poll_now()

        def worker():
            try:
                if self._actor_factory is not None:
                    actor = self._actor_factory(cfg)
                else:
                    actor = FastDesktopActor(get_service(), OpenAIResponsesFastVisionClient(cfg), config=cfg)
                result = actor.run(
                    owner=key,
                    goal=payload.goal.strip(),
                    window_hint=payload.window_hint,
                    interrupt_token=run.token,
                    steering_queue=run.steering,
                    on_frame_event=on_frame_event,
                )
                with self._lock:
                    state.status = result.status
                    state.summary = result.summary
                    state.steps_executed = result.steps_executed
                    state.llm_turns = result.llm_turns
                    state.interrupt_reason = result.interrupt_reason
                    state.confirmation_reason = result.confirmation_reason
                    state.trace = list(result.trace)
            except Exception as exc:
                LOGGER.warning('Voice desktop operation %s failed: %s', op_id, exc)
                with self._lock:
                    state.status = 'error'
                    state.summary = f'{type(exc).__name__}: {exc}'
            finally:
                unregister_active_run(key, run)

        thread = threading.Thread(target=worker, name=f'voice-desktop-{op_id}', daemon=True)
        thread.start()
        return {
            'ok': True,
            'accepted': True,
            'operation_id': op_id,
            'status': 'running',
            'notice': '已开始在执行设备后台操控桌面；你可以继续说话，随时插话转向或喊停（鼠标键盘共享，双击 Esc 或点击停止按钮可中断）。',
        }

    def _snapshot(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            op = self._operations.get(session_id)
            pusher = self._pushers.get(session_id)
            return {
                'ok': True,
                'watching': bool(pusher and pusher.is_running),
                'pushed_frames': pusher.pushed_count if pusher else 0,
                'operation': {
                    'operation_id': op.operation_id,
                    'goal': op.goal,
                    'status': op.status,
                    'summary': op.summary,
                    'steps_executed': op.steps_executed,
                    'llm_turns': op.llm_turns,
                    'interrupt_reason': op.interrupt_reason,
                    'confirmation_reason': op.confirmation_reason,
                    'trace': list(op.trace),
                } if op is not None else None,
            }
