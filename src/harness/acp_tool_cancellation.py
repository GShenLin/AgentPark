"""Thread-safe registry for active ACP turns supporting ACP v2 `tool_call/cancel`."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import os
import threading
from typing import Callable


class AcpToolCancelUnsupportedError(RuntimeError):
    """Raised when an ACP node/tool cannot accept per-tool cancellation."""


class AcpToolCancelNotActiveError(RuntimeError):
    """Raised when no active matching ACP tool call exists for cancellation."""


@dataclass
class AcpToolCancelHandle:
    protocol_version: int
    session_id: str
    is_tool_active: Callable[[str], bool]
    is_tool_cancellable: Callable[[str], bool]
    _lock: threading.Lock
    _pending_call_ids: deque[str]
    _requested: set[str]

    @classmethod
    def create(
        cls,
        *,
        protocol_version: int,
        session_id: str,
        is_tool_active: Callable[[str], bool],
        is_tool_cancellable: Callable[[str], bool],
    ) -> AcpToolCancelHandle:
        return cls(
            protocol_version=int(protocol_version),
            session_id=str(session_id or ""),
            is_tool_active=is_tool_active,
            is_tool_cancellable=is_tool_cancellable,
            _lock=threading.Lock(),
            _pending_call_ids=deque(),
            _requested=set(),
        )

    def enqueue(self, call_id: str) -> None:
        clean = str(call_id or "").strip()
        if not clean:
            return
        with self._lock:
            if clean not in self._requested:
                self._requested.add(clean)
                self._pending_call_ids.append(clean)

    def drain_pending(self) -> list[str]:
        with self._lock:
            items = list(self._pending_call_ids)
            self._pending_call_ids.clear()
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

    def request_cancel(self, config_path: str, call_id: str) -> dict[str, object]:
        key = self._key(config_path)
        clean_call_id = str(call_id or "").strip()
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
        if handle.protocol_version < 2:
            raise AcpToolCancelUnsupportedError(
                f"当前 ACP 会话协商协议为 ACP v{handle.protocol_version}，不支持取消单个工具调用"
                "（需要目标支持 ACP v2 及 tool_call/cancel）；请使用节点级「停止」中断当前轮次。"
            )
        if not handle.is_tool_cancellable(clean_call_id):
            raise AcpToolCancelUnsupportedError(
                "当前工具调用未声明支持单次取消（ACP v2 capabilities.cancel），"
                "无法单独停止；请使用节点级「停止」中断当前轮次。"
            )
        handle.enqueue(clean_call_id)
        return {
            "session_id": handle.session_id,
            "call_id": clean_call_id,
            "protocol_version": handle.protocol_version,
        }
