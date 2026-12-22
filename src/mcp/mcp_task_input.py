"""Fail-closed WebUI interaction bridge for MCP Tasks MRTR `input_required` and SDK `elicitation/create`."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
import time
from typing import Any

import anyio

from src.mcp.mcp_task_schema import (
    SUPPORTED_ELICITATION_METHOD as _SUPPORTED_ELICITATION_METHOD,
    parse_mrtr_request_spec as _parse_mrtr_request_spec,
    validate_against_requested_schema as _validate_against_requested_schema,
)

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from src.runtime_context.agent_runtime_context import AgentRuntimeContext, RUNTIME_CONTEXT_ATTR
from src.tool.tool_tasks import report_tool_progress
from src.user_interaction_notice import interaction_notice
from src.user_interaction_schema import normalize_interaction_schema
from src.user_interaction_store import (
    close_pending_interaction,
    create_node_interaction,
    read_interaction_request,
)

_ACTION_OPTIONS = [
    {"value": "accept", "label": "同意 / 提交", "disabled": False},
    {"value": "decline", "label": "拒绝", "disabled": False},
    {"value": "cancel", "label": "取消", "disabled": False},
]
_VALID_ACTIONS = frozenset({"accept", "decline", "cancel"})
_MAX_INPUT_REQUESTS = 8


def _parse_user_content(raw_text: str) -> dict[str, Any]:
    text = str(raw_text or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"value": text}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


async def _await_interaction(
    *, schema: dict[str, Any], graph_id: str, node_id: str, node_name: str, cancel_source: object, timeout_sec: int
) -> dict[str, Any]:
    item = create_node_interaction(
        schema=schema, timeout_sec=timeout_sec, graph_id=graph_id, node_id=node_id, node_name=node_name or node_id
    )
    deadline = time.monotonic() + float(timeout_sec)
    report_tool_progress(interaction_notice(item, "user_interaction_created"), request_report=True)
    try:
        while True:
            raise_if_cancel_requested(cancel_source)
            item = read_interaction_request(item["id"])
            if time.monotonic() >= deadline:
                item = close_pending_interaction(item["id"], "MCP task input timed out.", status="expired")
                break
            if item["status"] != "pending":
                break
            await anyio.sleep(0.15)
    finally:
        if item["status"] == "pending":
            with anyio.CancelScope(shield=True):
                item = close_pending_interaction(item["id"], "MCP task input is no longer pending.")
        report_tool_progress(interaction_notice(item, "user_interaction_" + item["status"]))
    return item


def _build_mrtr_schema(
    *, server_name: str, tool_name: str, message: str, supported_specs: list[tuple[str, str, dict[str, Any] | None]]
) -> dict[str, Any]:
    description_lines = [f"MCP 服务：{server_name}", f"远端工具：{tool_name}"]
    if message:
        description_lines.append(f"提示：{message}")
    fields: list[dict[str, Any]] = []
    for idx, (req_id, req_msg, req_schema) in enumerate(supported_specs):
        detail = f"{req_id}: {req_msg}" if req_msg else req_id
        fields.append({
            "id": f"action_{idx}", "type": "select", "label": f"输入请求 [{detail}] 决定",
            "required": True, "default": "decline", "options": _ACTION_OPTIONS,
        })
        schema_hint = json.dumps(req_schema, ensure_ascii=False)[:900] if isinstance(req_schema, dict) else ""
        fields.append({
            "id": f"content_{idx}", "type": "textarea",
            "label": f"输入请求 [{req_id}] 填写内容（JSON 对象，须满足 requestedSchema 约束）",
            "required": False, "description": schema_hint,
        })
    return normalize_interaction_schema(
        title=f"MCP 任务需要输入：{server_name}/{tool_name}",
        description="\n".join(description_lines),
        fields=fields,
        confirm_label="提交",
    )


def build_mcp_task_input_handler(
    *,
    server_name: str,
    tool_name: str,
    graph_id: str,
    node_id: str,
    node_name: str = "",
    cancel_source: object = None,
    timeout_sec: float = 300.0,
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Create an async fail-closed WebUI interaction bridge for MRTR `input_required` states."""
    bounded_timeout = max(1, min(3600, int(timeout_sec)))

    async def handle_input(polled: dict[str, Any]) -> dict[str, Any]:
        raw_reqs = polled.get("inputRequests")
        pending_reqs = raw_reqs if isinstance(raw_reqs, dict) and raw_reqs else None
        message = str(polled.get("statusMessage") or polled.get("message") or "").strip()

        if pending_reqs is not None:
            responses: dict[str, Any] = {}
            supported_specs: list[tuple[str, str, dict[str, Any] | None]] = []
            for req_id, req_spec in list(pending_reqs.items())[:_MAX_INPUT_REQUESTS]:
                supported, req_msg, req_schema = _parse_mrtr_request_spec(req_spec)
                if not supported:
                    responses[req_id] = {"action": "decline"}
                else:
                    supported_specs.append((req_id, req_msg, req_schema))
            for req_id in pending_reqs:
                if req_id not in responses and all(item[0] != req_id for item in supported_specs):
                    responses[req_id] = {"action": "decline"}
            if not supported_specs:
                return {"inputResponses": responses}

            schema = _build_mrtr_schema(
                server_name=server_name, tool_name=tool_name, message=message, supported_specs=supported_specs
            )
            item = await _await_interaction(
                schema=schema, graph_id=graph_id, node_id=node_id, node_name=node_name,
                cancel_source=cancel_source, timeout_sec=bounded_timeout,
            )
            values = (item.get("response") or {}).get("values") if item["status"] == "submitted" and isinstance(item.get("response"), dict) else None
            for idx, (req_id, _req_msg, req_schema) in enumerate(supported_specs):
                action = values.get(f"action_{idx}") if isinstance(values, dict) else None
                if not isinstance(action, str) or action not in _VALID_ACTIONS:
                    responses[req_id] = {"action": "decline"}
                elif action == "accept":
                    parsed = _parse_user_content(values.get(f"content_{idx}", ""))
                    if _validate_against_requested_schema(parsed, req_schema):
                        responses[req_id] = {"action": "accept", "content": parsed}
                    else:
                        responses[req_id] = {"action": "decline"}
                else:
                    responses[req_id] = {"action": action}
            return {"inputResponses": responses}

        schema = normalize_interaction_schema(
            title=f"MCP 任务需要输入：{server_name}/{tool_name}",
            description=f"MCP 服务：{server_name}\n远端工具：{tool_name}" + (f"\n提示：{message}" if message else ""),
            fields=[
                {"id": "action", "type": "select", "label": "处理决定", "required": True, "default": "decline", "options": _ACTION_OPTIONS},
                {"id": "content", "type": "textarea", "label": "输入内容（JSON 对象或文本）", "required": False},
            ],
            confirm_label="提交",
        )
        item = await _await_interaction(
            schema=schema, graph_id=graph_id, node_id=node_id, node_name=node_name,
            cancel_source=cancel_source, timeout_sec=bounded_timeout,
        )
        values = (item.get("response") or {}).get("values") if item["status"] == "submitted" and isinstance(item.get("response"), dict) else None
        if not isinstance(values, dict) or values.get("action") != "accept":
            raise CancellationRequested(f"MCP task input for {server_name}/{tool_name} was declined or cancelled.")
        return {"input": _parse_user_content(values.get("content", ""))}

    return handle_input


def build_sdk_elicitation_callback(
    *, server_name: str, tool_name: str, graph_id: str, node_id: str, node_name: str = "",
    cancel_source: object = None, timeout_sec: float = 300.0,
):
    """Build an MCP SDK 1.28 `ClientSession(..., elicitation_callback=...)` callback backed by WebUI."""
    mrtr_handler = build_mcp_task_input_handler(
        server_name=server_name, tool_name=tool_name, graph_id=graph_id, node_id=node_id,
        node_name=node_name, cancel_source=cancel_source, timeout_sec=timeout_sec,
    )

    async def elicitation_callback(_context: Any, params: Any) -> Any:
        import mcp.types as mcp_types

        raw = params.model_dump(by_alias=True, exclude_none=True) if hasattr(params, "model_dump") else dict(params or {})
        out = await mrtr_handler({"statusMessage": str(raw.get("message") or ""), "inputRequests": {"elicitation": {"method": _SUPPORTED_ELICITATION_METHOD, "params": raw}}})
        entry = (out.get("inputResponses") or {}).get("elicitation") or {"action": "decline"}
        action = entry.get("action") if entry.get("action") in _VALID_ACTIONS else "decline"
        content = entry.get("content") if action == "accept" and isinstance(entry.get("content"), dict) else None
        return mcp_types.ElicitResult(action=action, content=content)

    return elicitation_callback


def _trusted_agent_identity(agent: object | None) -> tuple[str, str, str] | None:
    """Resolve trusted (graph_id, node_id, node_name) strictly from AgentRuntimeContext; never stale agent.config."""
    if agent is None:
        return None
    bound = getattr(agent, RUNTIME_CONTEXT_ATTR, None)
    if isinstance(bound, AgentRuntimeContext):
        graph_id = str(bound.graph_id or "").strip()
        node_id = str(bound.node_id or "").strip()
        if not graph_id or not node_id:
            return None
        return graph_id, node_id, node_id
    graph_id = str(getattr(agent, "_agentpark_graph_id", "") or "").strip()
    node_id = str(getattr(agent, "_agentpark_node_id", "") or "").strip()
    if not graph_id or not node_id:
        return None
    return graph_id, node_id, node_id


def mcp_task_input_handler_for_agent(
    agent: object | None, *, server_name: str, tool_name: str, cancel_source: object = None,
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None:
    identity = _trusted_agent_identity(agent)
    if identity is None:
        return None
    graph_id, node_id, node_name = identity
    return build_mcp_task_input_handler(
        server_name=server_name, tool_name=tool_name, graph_id=graph_id,
        node_id=node_id, node_name=node_name, cancel_source=cancel_source,
    )


def sdk_elicitation_callback_for_agent(
    agent: object | None, *, server_name: str, tool_name: str, cancel_source: object = None,
):
    identity = _trusted_agent_identity(agent)
    if identity is None:
        return None
    graph_id, node_id, node_name = identity
    return build_sdk_elicitation_callback(
        server_name=server_name, tool_name=tool_name, graph_id=graph_id,
        node_id=node_id, node_name=node_name, cancel_source=cancel_source,
    )


__all__ = [
    "build_mcp_task_input_handler",
    "build_sdk_elicitation_callback",
    "mcp_task_input_handler_for_agent",
    "sdk_elicitation_callback_for_agent",
]
