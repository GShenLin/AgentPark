"""Server-to-client request routing and fail-closed interactive approval bridge for Codex."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import threading
import time
from typing import Any

from src.runtime_cancellation import raise_if_cancel_requested
from src.user_interaction_notice import interaction_notice
from src.user_interaction_store import (
    close_pending_interaction,
    create_node_interaction,
    read_interaction_request,
)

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
    on_dynamic_tool_call: Callable[[dict[str, Any]], dict[str, Any]] | None = None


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

    def set_handlers(self, handlers: CodexServerRequestHandlers | None) -> None:
        with self._lock:
            self._handlers = handlers or CodexServerRequestHandlers()

    def snapshot_handlers(self) -> CodexServerRequestHandlers:
        with self._lock:
            return self._handlers

    def has_custom_handler(self, method: str, handlers: CodexServerRequestHandlers | None = None) -> bool:
        active = handlers if handlers is not None else self.snapshot_handlers()
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            return active.on_approval is not None
        if method == "item/permissions/requestApproval":
            return active.on_permissions is not None
        if method == "mcpServer/elicitation/request":
            return active.on_elicitation is not None
        if method in {"item/tool/call", "dynamicTool/call"}:
            return active.on_dynamic_tool_call is not None
        return False

    def claim_request(self, generation: int, request_id: int) -> bool:
        """Atomically claim (generation, request_id) before executing any handler."""
        key = (int(generation), int(request_id))
        with self._lock:
            if key in self._claimed_request_keys:
                return False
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
            if not isinstance(result, dict):
                return {"permissions": {}, "scope": "turn"}, None, True
            return result, None, False

        if method == "mcpServer/elicitation/request":
            if active.on_elicitation is None:
                return {"action": "decline", "content": None, "_meta": None}, None, True
            result = active.on_elicitation(dict(params))
            if not isinstance(result, dict):
                return {"action": "decline", "content": None, "_meta": None}, None, True
            return result, None, False

        if method in {"item/tool/call", "dynamicTool/call"}:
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

        def run() -> None:
            try:
                result, rpc_error, declined = self.route(method, params, handlers=bound_handlers)
            except Exception as exc:
                result, rpc_error, declined = None, {
                    "code": -32603,
                    "message": f"Codex server request handler failed for {method!r}: {exc}",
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
                raise_if_cancel_requested(cancel_source)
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
