"""Node-bound voice call leases and asynchronous delegation to the existing runner."""
import asyncio
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.config_loader import ConfigLoader
from src.providers.voice_registry import voice_provider
from src.providers.voice_provider import VoiceCall, RtcVoiceCall, VoiceTaskUpdate
from src.providers.voice_control import VoiceControl
from src.voice_settings import node_voice_settings
from src.node_storage.node_memory_store import read_node_memory_text
from src.node_storage.node_config_service import node_config_service
from .node_voice_progress import voice_task_progress
from .node_request_tracking import find_completed_request
from .node_voice_records import VoiceFinish
from .node_voice_receipts import VoiceReceiptStore
from .node_voice_context import context_cursor, context_updates, voice_history_paths
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, SessionArchived, SessionNotFound, live_target, read_session
from src.node_storage.node_session_turns import inflight_sessions
from .request_access import has_owner_access
from .node_voice_draft import VoiceDraft
from .node_voice_annotations import VoiceAnnotations
from .execution_annotations import ExecutionAnnotationHost
from .execution_capture import ExecutionCapture
from .node_voice_screenshot import VoiceScreenshots, VoiceScreenshot
from .node_voice_desktop import VoiceDesktopControl
from .node_voice_tools import VoiceToolFeedback
from .shared import now_text


class VoiceOffer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sdp: str | None = Field(default=None, min_length=20, max_length=128_000)
    # Absence identifies an old page; it never selects a fallback protocol.
    # Negotiation accepts versioned identifiers so stale pages receive the explicit
    # refresh response; actual call protocols remain the closed VoiceProtocol union.
    protocols: list[Annotated[str, Field(pattern=r"^(openai-realtime|agentpark-voice|volcengine-rtc)-v[1-9][0-9]*$", max_length=80)]] | None = Field(default=None, max_length=8)


class VoiceDelegation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    delegation_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=32_000)
    composer: VoiceDraft | None = None


class VoiceDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    stage: str = Field(max_length=120)
    event: Literal["connected", "error", "ended"]
    detail: str = Field(default="", max_length=1500)


@dataclass
class VoiceLease:
    node_id: str
    graph_id: str
    owner: str
    expires: float
    tasks: dict[str, tuple[str, str]] = field(default_factory=dict)
    results: dict[str, dict] = field(default_factory=dict)
    started_at: str = field(default_factory=now_text)
    finished: VoiceFinish | None = None
    call: VoiceCall | RtcVoiceCall | None = None
    delegation: bool = True
    context_cursor: str = ""
    annotations: ExecutionAnnotationHost | None = None
    screenshots: dict[str, VoiceScreenshot] = field(default_factory=dict)
    screenshot_requests: dict[str, tuple] = field(default_factory=dict)
    visual_lock: object = field(default_factory=threading.RLock)
    visual_generation: int = 0
    conversation_id: str = DEFAULT_SESSION_ID

    def invalidate(self):
        self.screenshots.clear()
        self.screenshot_requests.clear()
        self.visual_generation += 1
        if self.annotations is not None:
            self.annotations.close()
            self.annotations = None

    def close_media(self):
        if self.call is not None and self.call.session is not None:
            self.call.session.close()
        if self.call is not None and self.call.screen is not None:
            self.call.screen.close()

    def close(self):
        self.invalidate()
        self.close_media()


class NodeVoiceApi:
    def __init__(self, core):
        self.core = core
        self._lock = threading.RLock()
        self._leases: dict[str, VoiceLease] = {}
        self._receipts = VoiceReceiptStore(core.graph_runtime)
        self.annotations = VoiceAnnotations(self)
        self.capture = ExecutionCapture(self)
        self.screenshot = VoiceScreenshots(self)
        self.desktop = VoiceDesktopControl(self)
        self.tools = VoiceToolFeedback(self)

    def _owner(self, request):
        return self.core.access_api.message_access_metadata(request)["_access_client_id"]

    def _lease(self, session_id, node_id, graph_id, request):
        self.core.node_ops.require_node_visible(node_id, graph_id, request)
        owner = self._owner(request)
        now = time.monotonic()
        for key in list(self._leases):
            if self._leases[key].expires <= now:
                self.desktop.close_session(key)
                self._leases[key].close()
                del self._leases[key]
        lease = self._leases.get(session_id)
        if lease is None or (lease.node_id, lease.graph_id, lease.owner) != (node_id, graph_id, owner):
            raise HTTPException(404, "语音会话不存在或已结束。")
        return lease

    def _validate_conversation(self, node_id, graph_id, conversation_id, request):
        if conversation_id != DEFAULT_SESSION_ID and not has_owner_access(request):
            raise HTTPException(403, "智能体会话需要设备所有者权限。")
        path = self.core.graph_runtime._node_config_path(node_id, graph_id)
        if not path:
            raise HTTPException(404, "智能体不存在。")
        try:
            read_session(path, conversation_id, active=True)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except SessionArchived as exc:
            raise HTTPException(409, str(exc)) from exc

    def _context(self, node_id, graph_id, request, conversation_id=DEFAULT_SESSION_ID):
        cfg = self.core.node_ops.get_node_instance_config(node_id, graph_id, request=request)["node"]
        if cfg.get("type_id") != "agent_node":
            raise HTTPException(400, "语音通话仅适用于 AI 智能体。")
        settings = node_voice_settings(cfg)
        provider_id = settings.provider_id
        if not provider_id:
            raise HTTPException(400, "请先在智能体的“语音设置”中选择语音 Provider。")
        config = ConfigLoader().get_provider_config(provider_id)
        runtime = self.core.graph_runtime
        history = read_node_memory_text(*voice_history_paths(runtime, node_id, graph_id, conversation_id), max_chars=12000)
        context = (f"智能体：{cfg.get('DisplayName') or node_id}\n"
                   f"智能体设定：{cfg.get('system_prompt', '')}\n"
                   f"最近历史（仅作背景，完整历史可向原智能体查询）：\n{history}")
        return config, context, settings

    async def describe(self, node_id: str, request: Request, graph_id: str = "default",
                       conversation_id: str = DEFAULT_SESSION_ID):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        self.core.node_ops.require_node_visible(node_id, graph_id, request)
        self._validate_conversation(node_id, graph_id, conversation_id, request)
        try:
            config, _, settings = await asyncio.to_thread(self._context, node_id, graph_id, request, conversation_id)
            provider = voice_provider(config)
            provider.validate(settings)
            result = {"transport": provider.transport, "protocol": provider.protocol}
            if provider.transport == 'webrtc':
                # Browser media has its own ICE connection, separate from Board RPC.
                result['ice_servers'] = list(self._ice_servers())
            return result
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    async def start(self, node_id: str, payload: VoiceOffer, request: Request, graph_id: str = "default",
                    conversation_id: str = DEFAULT_SESSION_ID):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        self.core.node_ops.require_node_visible(node_id, graph_id, request)
        self._validate_conversation(node_id, graph_id, conversation_id, request)
        owner = self._owner(request)
        try:
            cursor = await asyncio.to_thread(context_cursor, self.core.graph_runtime, node_id, graph_id,
                                             conversation_id=conversation_id)
            config, context, settings = await asyncio.to_thread(self._context, node_id, graph_id, request, conversation_id)
            provider = voice_provider(config)
            provider.validate(settings)
            if payload.protocols is None or provider.protocol not in payload.protocols:
                raise HTTPException(409, "语音页面版本与服务不一致，请刷新当前页面后重新拨号；若仍出现，请更新该网址的前端。")
            if provider.transport == "webrtc":
                if payload.sdp is None or not payload.sdp.startswith("v=0") or "m=audio" not in payload.sdp:
                    raise HTTPException(400, "缺少有效的麦克风 WebRTC offer。")
            elif payload.sdp is not None:
                raise HTTPException(409, "语音供应商已切换，请重新拨号。")
            servers = self._ice_servers() if provider.server_media else ()
            answer = await provider.create_call(config, payload.sdp, context, settings, ice_servers=servers)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        session_id = uuid.uuid4().hex
        try:
            with self._lock:
                now = time.monotonic()
                for key in list(self._leases):
                    if self._leases[key].expires <= now:
                        self._leases.pop(key).close()
                lease = VoiceLease(node_id, graph_id, owner, now + 3600, conversation_id=conversation_id,
                                   call=answer, delegation=provider.delegation, context_cursor=cursor)
                self._receipts.register(node_id, graph_id, session_id, owner, lease.started_at,
                                        node_owned_dialogue=provider.node_owned_dialogue, conversation_id=conversation_id)
                self._leases[session_id] = lease
        except BaseException:
            if answer.session is not None:
                await answer.session.aclose()
            if answer.screen is not None:
                await asyncio.to_thread(answer.screen.close)
            raise
        return {"session_id": session_id, **answer.connection(), "model": answer.model,
                "protocol": answer.protocol}

    async def control(self, node_id: str, session_id: str, payload: VoiceControl,
                      request: Request, graph_id: str = "default"):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        with self._lock:
            lease = self._lease(session_id, node_id, graph_id, request)
            if lease.finished is not None or not isinstance(lease.call, RtcVoiceCall):
                raise HTTPException(409, "RTC 通话未开启或已经结束。")
            session = lease.call.session
        try:
            await session.control(payload)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True}

    def _ice_servers(self) -> tuple[dict, ...]:
        service = self.core.peer_api.service
        servers = [{"urls": url} for url in service.store.settings.stun_urls]
        if service.ice_lease is not None:
            service.ice_lease.require_fresh()
            servers.extend(server.model_dump() for server in service.ice_lease.ice_servers)
        return tuple(servers)

    async def close(self):
        with self._lock:
            calls = [lease.call for lease in self._leases.values() if lease.call is not None]
            for lease in self._leases.values():
                lease.invalidate()
            self._leases.clear()
        await asyncio.gather(*(call.session.aclose() for call in calls if call.session is not None))
        await asyncio.gather(*(asyncio.to_thread(call.screen.close) for call in calls
                               if call is not None and call.screen is not None))

    def delegate(self, node_id: str, session_id: str, payload: VoiceDelegation,
                 request: Request, graph_id: str = "default"):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        with self._lock:
            lease = self._lease(session_id, node_id, graph_id, request)
            if lease.finished is not None:
                raise HTTPException(409, "语音通话已结束。")
            if not lease.delegation:
                raise HTTPException(400, "此语音供应商不支持智能体任务委派。")
            identity = payload.model_dump_json()
            previous = lease.tasks.get(payload.delegation_id)
            if previous:
                if previous[1] != identity:
                    raise HTTPException(409, "同一个语音任务编号不能重复提交不同内容。")
                return {"request_id": previous[0], "duplicate": True}
            if len(lease.tasks) >= 200:
                raise HTTPException(409, "本次通话的任务数量已达上限，请重新开始通话。")
            if not payload.text.strip():
                raise HTTPException(400, "语音任务内容不能为空。")
            self._validate_conversation(node_id, graph_id, lease.conversation_id, request)
            request_id = uuid.uuid4().hex
            item = {
                "payload": payload.composer.message(payload.text) if payload.composer else payload.text, "trace_id": request_id,
                "source": "voice_call", "idempotency_key": f"voice:{session_id}:{payload.delegation_id}",
            }
            if lease.conversation_id != DEFAULT_SESSION_ID or has_owner_access(request):
                item["session_id"] = lease.conversation_id
            self.core.node_ops.enqueue_node_instance_pending(node_id, item, graph_id, request)
            lease.tasks[payload.delegation_id] = (request_id, identity)
            return {"request_id": request_id, "duplicate": False}

    def context(self, node_id: str, session_id: str, request: Request,
                graph_id: str = "default", after: str | None = None):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        with self._lock:
            lease = self._lease(session_id, node_id, graph_id, request)
            if lease.finished is not None:
                raise HTTPException(409, "语音通话已结束。")
            cursor = lease.context_cursor if after is None else after
        return context_updates(self.core.graph_runtime, node_id, graph_id, cursor, conversation_id=lease.conversation_id)

    def task(self, node_id: str, session_id: str, request_id: str,
             request: Request, graph_id: str = "default"):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        with self._lock:
            lease = self._lease(session_id, node_id, graph_id, request)
            if request_id not in {item[0] for item in lease.tasks.values()}:
                raise HTTPException(404, "语音任务不存在。")
            if request_id in lease.results:
                return lease.results[request_id]
            path = self.core.graph_runtime._node_config_path(node_id, graph_id)
            cfg = node_config_service.read_strict(path)
            completed = find_completed_request(cfg, request_id)
            if completed:
                result = {"status": "failed" if completed["role"] == "system" else "completed",
                          "text": completed["message"]}
                lease.results[request_id] = result
                return result
            store, key = live_target(self.core, node_id, lease.conversation_id)
            live = store.get(graph_id, key)
            if live.get("trace_id") == request_id:
                return {"status": "running", "text": voice_task_progress(live)}
            pending = cfg.get("pending") or []
            inflight = inflight_sessions(cfg).get(lease.conversation_id, {})
            if inflight.get("trace_id") == request_id:
                return {"status": "running", "text": ""}
            if any(item.get("trace_id") == request_id for item in pending):
                return {"status": "queued", "text": ""}
            # Cancellation clears pending/inflight without always writing a completion record.
            return {"status": "cancelled", "text": "任务已不在执行队列中，未取得完成结果；不能视为成功。"}

    def diagnostic(self, node_id: str, session_id: str, payload: VoiceDiagnostic,
                   request: Request, graph_id: str = "default"):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        with self._lock:
            self._lease(session_id, node_id, graph_id, request)
            self.core.graph_runtime._log_graph_event(
                graph_id, "voice_connection", node_id=node_id, voice_session_id=session_id,
                stage=payload.stage, status=payload.event, detail=payload.detail,
            )
        return {"ok": True}

    async def deliver_update(self, node_id: str, session_id: str, request_id: str,
                    request: Request, graph_id: str = "default"):
        """Read the authorized task state ourselves; clients cannot invent task progress."""
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        with self._lock:
            lease = self._lease(session_id, node_id, graph_id, request)
            if lease.finished is not None:
                raise HTTPException(409, "语音通话已结束。")
            if lease.call is None or lease.call.session is None:
                raise HTTPException(400, "此语音供应商通过客户端返回任务结果。")
            delegation_id = next((key for key, value in lease.tasks.items() if value[0] == request_id), None)
            if delegation_id is None:
                raise HTTPException(404, "语音任务不存在。")
            session = lease.call.session
        result = await asyncio.to_thread(self.task, node_id, session_id, request_id, request, graph_id)
        try:
            status = await session.deliver_update(delegation_id, VoiceTaskUpdate(task_id=request_id, **result))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**result, "delivery": status}

    def finish(self, node_id: str, session_id: str, payload: VoiceFinish,
               request: Request, graph_id: str = "default"):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        self.core.node_ops.require_node_visible(node_id, graph_id, request)
        owner = self._owner(request)
        with self._lock:
            record_id = self._receipts.finish(node_id, graph_id, session_id, owner, payload)
            lease = self._leases.get(session_id)
            if lease is not None:
                lease.finished = payload
                lease.expires = time.monotonic() + 3600
                self.desktop.close_session(session_id)
                lease.invalidate()
        # A gateway-backed screen sink performs network I/O when it closes.
        # Never keep other nodes waiting on the ordinary hang-up path.
        if lease is not None:
            lease.close_media()
        self.core.graph_runtime._log_graph_event(
            graph_id, "node_voice_recorded", node_id=node_id, record_id=record_id,
        )
        return {"ok": True, "record_id": record_id}

    def end(self, node_id: str, session_id: str, request: Request, graph_id: str = "default"):
        graph_id = self.core.graph_runtime._sanitize_graph_id(graph_id)
        with self._lock:
            lease = self._lease(session_id, node_id, graph_id, request)
            self._receipts.abandon(node_id, graph_id, session_id, lease.owner)
            self.desktop.close_session(session_id)
            lease.invalidate()
            del self._leases[session_id]
        lease.close_media()
        return {"ok": True}
