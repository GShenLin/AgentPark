"""Server-to-client request routing and fail-closed interactive approval bridge for Codex."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import threading
import time
from typing import Any

from src.runtime_cancellation import CancellationRequested, is_cancel_requested, raise_if_cancel_requested
from src.user_interaction_notice import interaction_notice
from src.user_interaction_store import (
    close_pending_interaction,
    create_node_interaction,
    read_interaction_request,
)
from .dynamic_tools import DynamicToolRegistry

logger = logging.getLogger(__name__)

_DECISION_LABELS = {
    "accept": "允许本次",
    "acceptForSession": "本会话允许同类操作",
    "decline": "拒绝",
    "cancel": "取消",
}


@dataclass(frozen=True)
class CodexServerRequestHandlers:
    on_approval: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None
    on_permissions: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    on_elicitation: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    on_user_input: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    on_dynamic_tool_call: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    dynamic_tools: DynamicToolRegistry | None = None


def _allowed_decisions_from_params(params: dict[str, Any]) -> list[str]:
    """Extract server-permitted decisions; explicit empty/invalid lists fail closed to decline only."""
    if "availableDecisions" in params and params["availableDecisions"] is not None:
        raw = params["availableDecisions"]
        if not isinstance(raw, list):
            return ["decline"]
        allowed: list[str] = []
        for entry in raw:
            if isinstance(entry, str) and entry in _DECISION_LABELS and entry not in allowed:
                allowed.append(entry)
        if "decline" not in allowed:
            allowed.append("decline")
        return allowed
    return ["accept", "decline"]


class ServerRequestRouter:
    """Routes Codex app-server requests with atomic pre-execution deduplication."""

    def __init__(self, handlers: CodexServerRequestHandlers | None = None) -> None:
        self._lock = threading.RLock()
        self._handlers = handlers or CodexServerRequestHandlers()
        self._claimed_approval_ids: set[str] = set()
        self._claimed_request_keys: set[tuple[int, int]] = set()
        self._turn_scope_armed = False
        self._active_thread_id: str | None = None
        self._active_turn_ids: frozenset[str] = frozenset()
        self._active_tool_cancels: dict[str, threading.Event] = {}

    def set_handlers(self, handlers: CodexServerRequestHandlers | None) -> None:
        with self._lock:
            self._handlers = handlers or CodexServerRequestHandlers()

    def snapshot_handlers(self) -> CodexServerRequestHandlers:
        with self._lock:
            return self._handlers

    def set_active_turn(self, thread_id: str | None, turn_ids: set[str] | frozenset[str] | None = None) -> None:
        with self._lock:
            self._turn_scope_armed = True
            self._active_thread_id = str(thread_id or "").strip() or None
            self._active_turn_ids = frozenset(
                str(tid).strip() for tid in (turn_ids or ()) if isinstance(tid, str) and tid.strip()
            )

    def clear_active_turn(self) -> None:
        with self._lock:
            self._active_thread_id = None
            self._active_turn_ids = frozenset()

    def cancel_tool_call(self, call_id: str) -> bool:
        key = str(call_id or "").strip()
        if not key:
            return False
        with self._lock:
            event = self._active_tool_cancels.pop(key, None)
        if event is None:
            return False
        event.set()
        return True

    def cancel_all_tool_calls(self) -> int:
        with self._lock:
            events = list(self._active_tool_cancels.values())
            self._active_tool_cancels.clear()
        for event in events:
            event.set()
        return len(events)

    def has_custom_handler(self, method: str, handlers: CodexServerRequestHandlers | None = None) -> bool:
        active = handlers if handlers is not None else self.snapshot_handlers()
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            return active.on_approval is not None
        if method == "item/permissions/requestApproval":
            return active.on_permissions is not None
        if method == "mcpServer/elicitation/request":
            return active.on_elicitation is not None
        if method in {"item/tool/requestUserInput", "requestUserInput"}:
            return active.on_user_input is not None
        if method in {"item/tool/call", "dynamicTool/call"}:
            return active.dynamic_tools is not None or active.on_dynamic_tool_call is not None
        return False

    def claim_request(self, generation: int, request_id: int) -> bool:
        """Atomically claim (generation, request_id) before executing any handler."""
        key = (int(generation), int(request_id))
        with self._lock:
            if key in self._claimed_request_keys:
                return False
            if len(self._claimed_request_keys) >= 2048:
                self._claimed_request_keys.clear()
            self._claimed_request_keys.add(key)
            return True

    def route(
        self,
        method: str,
        params: dict[str, Any],
        *,
        handlers: CodexServerRequestHandlers | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
        """Return (result, rpc_error, declined_by_default)."""
        active = handlers if handlers is not None else self.snapshot_handlers()

        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            approval_id = str(params.get("approvalId") or "").strip()
            if approval_id:
                with self._lock:
                    if approval_id in self._claimed_approval_ids:
                        return {"decision": "decline"}, None, True
                    if len(self._claimed_approval_ids) >= 2048:
                        self._claimed_approval_ids.clear()
                    self._claimed_approval_ids.add(approval_id)
            if active.on_approval is None:
                return {"decision": "decline"}, None, True
            allowed = set(_allowed_decisions_from_params(params))
            result = active.on_approval(method, dict(params))
            decision = result.get("decision") if isinstance(result, dict) else None
            if not isinstance(decision, str) or decision not in allowed:
                return {"decision": "decline"}, None, True
            return {"decision": decision}, None, False

        if method == "item/permissions/requestApproval":
            if active.on_permissions is None:
                return {"permissions": {}, "scope": "turn"}, None, True
            result = active.on_permissions(dict(params))
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("permissions"), dict)
                or result.get("scope") not in {"turn", "session"}
            ):
                return {"permissions": {}, "scope": "turn"}, None, True
            return result, None, False

        if method == "mcpServer/elicitation/request":
            if active.on_elicitation is None:
                return {"action": "decline", "content": None, "_meta": None}, None, True
            result = active.on_elicitation(dict(params))
            if not isinstance(result, dict) or result.get("action") not in {"accept", "decline", "cancel"}:
                return {"action": "decline", "content": None, "_meta": None}, None, True
            return result, None, False

        if method in {"item/tool/requestUserInput", "requestUserInput"}:
            if active.on_user_input is None:
                return {"answers": {}}, None, True
            result = active.on_user_input(dict(params))
            if not isinstance(result, dict) or not isinstance(result.get("answers"), dict):
                return {"answers": {}}, None, True
            return result, None, False

        if method in {"item/tool/call", "dynamicTool/call"}:
            if active.dynamic_tools is not None:
                return active.dynamic_tools.execute_call(dict(params), threading.Event()), None, False
            if active.on_dynamic_tool_call is None:
                return None, {
                    "code": -32601,
                    "message": f"AgentPark Codex Node has no dynamic tool handler registered for {method!r}.",
                }, True
            result = active.on_dynamic_tool_call(dict(params))
            if not isinstance(result, dict):
                return None, {
                    "code": -32603,
                    "message": f"Dynamic tool handler for {method!r} returned a non-object result.",
                }, False
            return result, None, False

        return None, {
            "code": -32601,
            "message": f"AgentPark Codex Node does not implement server request {method!r}.",
        }, True

    def _begin_dynamic_tool_call(
        self, params: dict[str, Any], *, fallback_key: str
    ) -> tuple[str, threading.Event | None, dict[str, Any] | None]:
        call_id = str(params.get("callId") or "").strip()
        tracking_key = call_id or fallback_key
        req_thread = str(params.get("threadId") or "").strip()
        req_turn = str(params.get("turnId") or "").strip()
        with self._lock:
            if self._turn_scope_armed:
                if not self._active_thread_id or req_thread != self._active_thread_id:
                    return tracking_key, None, {"code": -32602, "message": "Tool request outside the active turn"}
                if self._active_turn_ids and req_turn not in self._active_turn_ids:
                    return tracking_key, None, {"code": -32602, "message": "Tool request outside the active turn"}
            if call_id and call_id in self._active_tool_cancels:
                return tracking_key, None, {"code": -32602, "message": "Duplicate tool call ID"}
            cancel_event = threading.Event()
            self._active_tool_cancels[tracking_key] = cancel_event
            return tracking_key, cancel_event, None

    def _finish_dynamic_tool_call(self, tracking_key: str, cancel_event: threading.Event) -> None:
        with self._lock:
            if self._active_tool_cancels.get(tracking_key) is cancel_event:
                self._active_tool_cancels.pop(tracking_key, None)

    def dispatch(
        self,
        *,
        generation: int,
        request_id: int,
        method: str,
        params: dict[str, Any],
        on_declined: Callable[[str, dict[str, Any]], None],
        on_reply: Callable[[dict[str, Any]], None],
    ) -> threading.Thread | None:
        """Dispatch a server request; returns worker thread when run asynchronously."""
        if not self.claim_request(generation, request_id):
            return None
        bound_handlers = self.snapshot_handlers()

        if method in {"item/tool/call", "dynamicTool/call"} and bound_handlers.dynamic_tools is not None:
            registry = bound_handlers.dynamic_tools
            tracking_key, cancel_event, scope_error = self._begin_dynamic_tool_call(
                params, fallback_key=f"__anon:{generation}:{request_id}"
            )
            if scope_error is not None or cancel_event is None:
                on_reply({"id": request_id, "error": scope_error})
                return None

            def run_tool() -> None:
                try:
                    result = registry.execute_call(dict(params), cancel_event)
                finally:
                    self._finish_dynamic_tool_call(tracking_key, cancel_event)
                if not cancel_event.is_set():
                    on_reply({"id": request_id, "result": result})

            worker = threading.Thread(target=run_tool, name=f"codex-tool-{generation}-{request_id}", daemon=True)
            worker.start()
            return worker

        def run() -> None:
            try:
                result, rpc_error, declined = self.route(method, params, handlers=bound_handlers)
            except Exception:
                logger.exception("Codex server request handler failed for %r", method)
                result, rpc_error, declined = None, {
                    "code": -32603,
                    "message": f"Codex server request handler failed for {method!r}.",
                }, False
            if declined:
                on_declined(method, params)
            if rpc_error is not None:
                on_reply({"id": request_id, "error": rpc_error})
            else:
                on_reply({"id": request_id, "result": result if isinstance(result, dict) else {}})

        if self.has_custom_handler(method, bound_handlers):
            worker = threading.Thread(target=run, name=f"codex-srv-req-{generation}-{request_id}", daemon=True)
            worker.start()
            return worker
        run()
        return None


def build_interactive_approval_handler(
    *,
    graph_id: str,
    node_id: str,
    cwd: str,
    emit_notice: Callable[[dict[str, Any]], None] | None = None,
    is_alive: Callable[[], bool] | None = None,
    cancel_source: object = None,
    timeout_sec: float = 300.0,
) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Fail-closed WebUI approval bridge honoring server `availableDecisions`."""

    def handle(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if is_cancel_requested(cancel_source) or (callable(is_alive) and not is_alive()):
            return {"decision": "decline"}
        is_command = method == "item/commandExecution/requestApproval"
        title = "Codex 命令执行审批" if is_command else "Codex 文件修改审批"
        approval_id = str(params.get("approvalId") or "").strip()
        allowed_list = _allowed_decisions_from_params(params)
        allowed_set = set(allowed_list)
        escalated = bool(params.get("escalated") or params.get("outsideSandbox") or params.get("reason"))
        header_lines = [f"工作目录：{cwd}", f"请求类型：{method}"]
        if approval_id:
            header_lines.append(f"审批 ID：{approval_id}")
        if escalated:
            header_lines.append("注意：该操作可能超出默认沙箱权限，请仔细核对后再批准。")
        schema = {
            "kind": "codex_approval",
            "title": title,
            "fields": [
                {
                    "id": "decision",
                    "type": "select",
                    "label": "审批决定",
                    "required": True,
                    "default": "decline",
                    "options": [
                        {"value": val, "label": _DECISION_LABELS[val], "disabled": False}
                        for val in allowed_list
                    ],
                }
            ],
            "confirm_label": "确认",
            "cancel_label": "拒绝",
            "description": "\n".join(header_lines)
            + "\n请求详情：\n"
            + json.dumps(params, ensure_ascii=False, indent=2),
        }
        item = create_node_interaction(
            schema=schema,
            timeout_sec=int(timeout_sec),
            graph_id=graph_id,
            node_id=node_id,
            node_name=node_id,
        )
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        try:
            if callable(emit_notice):
                emit_notice(interaction_notice(item, "user_interaction_created"))
            while True:
                try:
                    raise_if_cancel_requested(cancel_source)
                except CancellationRequested:
                    return {"decision": "decline"}
                if callable(is_alive) and not is_alive():
                    return {"decision": "decline"}
                item = read_interaction_request(item["id"])
                if time.monotonic() >= deadline:
                    item = close_pending_interaction(item["id"], "Codex approval timed out.", status="expired")
                    return {"decision": "decline"}
                if item["status"] != "pending":
                    if item["status"] != "submitted":
                        return {"decision": "decline"}
                    resp = item.get("response")
                    values = resp.get("values") if isinstance(resp, dict) else None
                    chosen = values.get("decision") if isinstance(values, dict) else None
                    # Fail closed: missing, empty, or disallowed decisions ALWAYS decline.
                    if isinstance(chosen, str) and chosen in allowed_set:
                        return {"decision": chosen}
                    return {"decision": "decline"}
                time.sleep(0.15)
        finally:
            if item["status"] == "pending":
                item = close_pending_interaction(item["id"], "Codex approval is no longer pending.")
            if callable(emit_notice):
                emit_notice(interaction_notice(item, "user_interaction_" + item["status"]))

    return handle


__all__ = [
    "CodexServerRequestHandlers",
    "ServerRequestRouter",
    "build_interactive_approval_handler",
]
