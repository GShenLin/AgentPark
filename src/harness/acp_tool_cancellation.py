"""Thread-safe registry for active ACP turns supporting `tool_call/cancel`."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import os
import threading
from typing import Callable


class AcpToolCancelUnsupportedError(RuntimeError):
    """Raised when an ACP node/tool cannot accept per-tool cancellation."""


class AcpToolCancelNotActiveError(RuntimeError):
    """Raised when no active matching ACP tool call exists for cancellation."""


@dataclass(frozen=True)
class AcpToolCancelRequest:
    call_id: str
    reason: str = ""


def format_tool_interrupt_message(tool_name: str, call_id: str, reason: str) -> str:
    clean_reason = str(reason or "").strip()
    label = str(tool_name or "").strip() or str(call_id or "").strip() or "tool"
    return (
        f"I stopped the running tool call `{label}` (call_id: {call_id}). "
        f"Reason: {clean_reason}"
    )


def dispatch_tool_cancellations(
    *,
    cancel_handle: AcpToolCancelHandle,
    client,
    parser,
    session_id: str,
    method: str,
    reason_supported: bool,
    stopped_tool_reasons: dict[str, str],
    on_interrupt_reason: Callable[[str], None],
    logger: logging.Logger,
) -> None:
    if not cancel_handle.tool_call_cancel_supported or not getattr(client, "primary_request_active", True):
        return
    for cancel_req in cancel_handle.drain_pending():
        call_id, reason = cancel_req.call_id, cancel_req.reason
        tool_name = parser.tool_name(call_id)
        if reason:
            stopped_tool_reasons[call_id] = reason
        if parser.is_tool_cancellable(call_id):
            def _on_cancel_error(err, cid=call_id) -> None:
                if getattr(err, "code", None) == -32602:
                    logger.debug("ACP tool_call/cancel raced with final tool status for %s: %s", cid, err)
                else:
                    logger.warning("ACP tool_call/cancel failed for %s: %s", cid, err)

            cancel_params: dict[str, object] = {"sessionId": session_id, "toolCallId": call_id}
            if reason and reason_supported:
                cancel_params["_meta"] = {"reason": reason}
            client.start_side_request(method, cancel_params, lambda _res: None, on_error=_on_cancel_error)
        if reason and not reason_supported:
            on_interrupt_reason(format_tool_interrupt_message(tool_name, call_id, reason))


@dataclass
class AcpToolCancelHandle:
    protocol_version: int
    session_id: str
    tool_call_cancel_supported: bool
    is_tool_active: Callable[[str], bool]
    is_tool_cancellable: Callable[[str], bool]
    _lock: threading.Lock
    _pending: deque[AcpToolCancelRequest]
    _requested: set[str]

    @classmethod
    def create(
        cls,
        *,
        protocol_version: int,
        session_id: str,
        is_tool_active: Callable[[str], bool],
        is_tool_cancellable: Callable[[str], bool],
        tool_call_cancel_supported: bool | None = None,
    ) -> AcpToolCancelHandle:
        resolved_version = int(protocol_version)
        resolved_supported = (
            bool(tool_call_cancel_supported)
            if tool_call_cancel_supported is not None
            else resolved_version >= 2
        )
        return cls(
            protocol_version=resolved_version,
            session_id=str(session_id or ""),
            tool_call_cancel_supported=resolved_supported,
            is_tool_active=is_tool_active,
            is_tool_cancellable=is_tool_cancellable,
            _lock=threading.Lock(),
            _pending=deque(),
            _requested=set(),
        )

    def enqueue(self, call_id: str, *, reason: str = "") -> None:
        clean = str(call_id or "").strip()
        if not clean:
            return
        clean_reason = str(reason or "").strip()
        with self._lock:
            if clean not in self._requested:
                self._requested.add(clean)
                self._pending.append(AcpToolCancelRequest(call_id=clean, reason=clean_reason))

    def drain_pending(self) -> list[AcpToolCancelRequest]:
        with self._lock:
            items = list(self._pending)
            self._pending.clear()
            return items


class AcpToolCancellationRegistry:
    """Maps node config paths to live ACP turn handles for per-tool cancellation."""

    _instance: AcpToolCancellationRegistry | None = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handles: dict[str, list[AcpToolCancelHandle]] = {}

    @classmethod
    def instance(cls) -> AcpToolCancellationRegistry:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @staticmethod
    def _key(config_path: str) -> str:
        raw = str(config_path or "").strip()
        return os.path.normcase(os.path.abspath(raw)) if raw else ""

    def register(self, config_path: str, handle: AcpToolCancelHandle) -> None:
        key = self._key(config_path)
        if not key:
            return
        with self._lock:
            self._handles.setdefault(key, []).append(handle)

    def unregister(self, config_path: str, handle: AcpToolCancelHandle) -> None:
        key = self._key(config_path)
        if not key:
            return
        with self._lock:
            bucket = self._handles.get(key)
            if not bucket:
                return
            try:
                bucket.remove(handle)
            except ValueError:
                pass
            if not bucket:
                self._handles.pop(key, None)

    def request_cancel(self, config_path: str, call_id: str, *, reason: str = "") -> dict[str, object]:
        key = self._key(config_path)
        clean_call_id = str(call_id or "").strip()
        clean_reason = str(reason or "").strip()
        if not key or not clean_call_id:
            raise AcpToolCancelNotActiveError("tool call is not active")
        with self._lock:
            handles = list(self._handles.get(key) or ())
        if not handles:
            raise AcpToolCancelNotActiveError("tool call is not active")

        # Prefer the handle that explicitly owns this active call_id.
        matching = [h for h in handles if h.is_tool_active(clean_call_id)]
        if not matching:
            raise AcpToolCancelNotActiveError("tool call is not active")

        handle = matching[0]
        if not handle.tool_call_cancel_supported:
            raise AcpToolCancelUnsupportedError(
                f"当前 ACP 会话协商协议为 ACP v{handle.protocol_version}，不支持取消单个工具调用"
                "（需要目标支持 ACP v2 及 tool_call/cancel 或声明 toolCallCancel 扩展）；请使用节点级「停止」中断当前轮次。"
            )
        if not handle.is_tool_cancellable(clean_call_id):
            raise AcpToolCancelUnsupportedError(
                "当前工具调用未声明支持单次取消（ACP capabilities.cancel），"
                "无法单独停止；请使用节点级「停止」中断当前轮次。"
            )
        handle.enqueue(clean_call_id, reason=clean_reason)
        return {
            "session_id": handle.session_id,
            "call_id": clean_call_id,
            "protocol_version": handle.protocol_version,
            "reason": clean_reason,
        }
