"""Fail-closed interactive WebUI bridges for Codex permissions, elicitation, and user input."""
from __future__ import annotations

from collections.abc import Callable
import json
import logging
import math
import time
from typing import Any

from src.runtime_cancellation import CancellationRequested, is_cancel_requested, raise_if_cancel_requested
from src.user_interaction_notice import interaction_notice
from src.user_interaction_questions import (
    MAX_QUESTION_FIELDS,
    OTHER_OPTION_VALUE,
    build_default_question_response,
    build_question_interaction_schema,
)
from src.user_interaction_schema import InteractionValidationError, normalize_interaction_schema
from src.user_interaction_store import (
    close_pending_interaction,
    create_node_interaction,
    read_interaction_request,
)
from .function_tool_schema import function_to_dynamic_tool

logger = logging.getLogger(__name__)

_PERMISSION_DECLINE = {"permissions": {}, "scope": "turn"}
_ELICITATION_DECLINE = {"action": "decline", "content": None, "_meta": None}
_ELICITATION_CANCEL = {"action": "cancel", "content": None, "_meta": None}
_USER_INPUT_EMPTY: dict[str, Any] = {"answers": {}}


def _poll_interaction_dialog(
    *, schema: dict[str, Any], graph_id: str, node_id: str, timeout_sec: float,
    timeout_message: str, close_message: str, emit_notice: Callable[[dict[str, Any]], None] | None = None,
    is_alive: Callable[[], bool] | None = None, cancel_source: object = None,
    timeout_response_extra: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Create and poll a durable WebUI interaction; always close pending state on exit."""
    if is_cancel_requested(cancel_source):
        return {}, "cancelled"
    if callable(is_alive) and not is_alive():
        return {}, "disconnected"
    item = create_node_interaction(
        schema=schema, timeout_sec=max(1, int(timeout_sec)),
        graph_id=graph_id, node_id=node_id, node_name=node_id,
    )
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    try:
        if callable(emit_notice):
            emit_notice(interaction_notice(item, "user_interaction_created"))
        while True:
            try:
                raise_if_cancel_requested(cancel_source)
            except CancellationRequested:
                return item, "cancelled"
            if callable(is_alive) and not is_alive():
                return item, "disconnected"
            item = read_interaction_request(item["id"])
            status = str(item.get("status") or "")
            if status != "pending":
                return item, status
            if time.monotonic() >= deadline:
                close_kwargs: dict[str, Any] = {"status": "expired"}
                if timeout_response_extra is not None:
                    close_kwargs["response_extra"] = timeout_response_extra
                item = close_pending_interaction(item["id"], timeout_message, **close_kwargs)
                return item, str(item.get("status") or "expired")
            time.sleep(0.15)
    finally:
        if item.get("status") == "pending":
            item = close_pending_interaction(item["id"], close_message)
        if callable(emit_notice):
            emit_notice(interaction_notice(item, "user_interaction_" + str(item.get("status") or "closed")))


def build_interactive_permissions_handler(
    *, graph_id: str, node_id: str, cwd: str, emit_notice: Callable[[dict[str, Any]], None] | None = None,
    is_alive: Callable[[], bool] | None = None, cancel_source: object = None, timeout_sec: float = 300.0,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Fail-closed WebUI bridge for Codex `item/permissions/requestApproval`."""

    def handle(params: dict[str, Any]) -> dict[str, Any]:
        requested_permissions = params.get("permissions")
        if not isinstance(requested_permissions, dict) or not requested_permissions:
            return dict(_PERMISSION_DECLINE)
        reason = str(params.get("reason") or "").strip()
        header_lines = [f"工作目录：{cwd}", "请求类型：item/permissions/requestApproval"]
        if reason:
            header_lines.append(f"原因：{reason}")
        schema = {
            "kind": "codex_permissions",
            "title": "Codex 权限提升审批",
            "fields": [{
                "id": "decision", "type": "select", "label": "权限审批决定", "required": True, "default": "decline",
                "options": [
                    {"value": "grant_turn", "label": "仅本回合授权", "disabled": False},
                    {"value": "grant_session", "label": "本会话授权", "disabled": False},
                    {"value": "decline", "label": "拒绝", "disabled": False},
                ],
            }],
            "confirm_label": "确认",
            "cancel_label": "拒绝",
            "description": "\n".join(header_lines) + "\n申请权限详情：\n" + json.dumps(requested_permissions, ensure_ascii=False, indent=2),
        }
        item, status = _poll_interaction_dialog(
            schema=schema, graph_id=graph_id, node_id=node_id, timeout_sec=timeout_sec,
            timeout_message="Codex permissions request timed out.",
            close_message="Codex permissions request is no longer pending.",
            emit_notice=emit_notice, is_alive=is_alive, cancel_source=cancel_source,
        )
        if status != "submitted":
            return dict(_PERMISSION_DECLINE)
        resp = item.get("response")
        values = resp.get("values") if isinstance(resp, dict) else None
        chosen = values.get("decision") if isinstance(values, dict) else None
        if chosen == "grant_turn":
            return {"permissions": dict(requested_permissions), "scope": "turn"}
        if chosen == "grant_session":
            return {"permissions": dict(requested_permissions), "scope": "session"}
        return dict(_PERMISSION_DECLINE)

    return handle


def _elicitation_form_schema(params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Build an AgentPark interaction schema for MCP elicitation and return `(schema, numeric_kinds)`."""
    server_name = str(params.get("serverName") or params.get("server") or "MCP Server").strip()
    message = str(params.get("message") or "").strip()
    mode = str(params.get("mode") or ("url" if params.get("url") and not params.get("requestedSchema") else "form")).strip()
    if mode == "url":
        url = str(params.get("url") or "").strip()
        if not url:
            raise ValueError("MCP URL elicitation requires a non-empty url.")
        description = "\n".join(filter(None, (f"MCP 服务：{server_name}", message, f"链接：{url}")))
        form = normalize_interaction_schema(
            title=f"MCP 授权确认：{server_name}",
            description=description,
            fields=[
                {
                    "id": "confirm_url",
                    "type": "checkbox",
                    "label": "我已核对并同意上述外部操作",
                    "required": True,
                    "default": False,
                }
            ],
            confirm_label="允许",
        )
        return {**form, "kind": "codex_elicitation", "cancel_label": "拒绝"}, {}

    req_schema = params.get("requestedSchema")
    if mode != "form" or not isinstance(req_schema, dict) or req_schema.get("type") != "object":
        raise ValueError("Unsupported Codex MCP elicitation schema.")
    properties = req_schema.get("properties")
    required = req_schema.get("required", [])
    if not isinstance(properties, dict) or not properties or not isinstance(required, list):
        raise ValueError("Invalid MCP elicitation properties or required field names.")
    fields: list[dict[str, Any]] = []
    numeric_kinds: dict[str, str] = {}
    for key, prop in properties.items():
        if not isinstance(key, str) or not isinstance(prop, dict):
            raise ValueError("Invalid MCP elicitation property entry.")
        field: dict[str, Any] = {
            "id": key,
            "label": str(prop.get("title") or key),
            "description": str(prop.get("description") or ""),
            "required": key in required,
        }
        kind = prop.get("type")
        if kind == "boolean":
            field["type"] = "checkbox"
            if isinstance(prop.get("default"), bool):
                field["default"] = prop["default"]
        elif kind in ("integer", "number"):
            field["type"] = "text"
            numeric_kinds[key] = kind
            if "default" in prop and not isinstance(prop["default"], bool) and isinstance(prop["default"], (int, float)):
                field["default"] = str(prop["default"])
        elif kind == "string":
            if isinstance(prop.get("oneOf"), list):
                field["type"] = "select"
                field["options"] = [
                    {"value": str(opt.get("const")), "label": str(opt.get("title") or opt.get("const"))}
                    for opt in prop["oneOf"]
                    if isinstance(opt, dict) and opt.get("const") is not None
                ]
            elif isinstance(prop.get("enum"), list):
                field["type"] = "select"
                field["options"] = [{"value": str(v), "label": str(v)} for v in prop["enum"]]
            else:
                field["type"] = "textarea"
            if isinstance(prop.get("default"), str):
                field["default"] = prop["default"]
        elif kind == "array":
            items = prop.get("items")
            if not isinstance(items, dict):
                raise ValueError("Missing MCP elicitation array items.")
            raw_opts = items.get("anyOf") or items.get("oneOf")
            if isinstance(raw_opts, list):
                options = [
                    {"value": str(opt.get("const")), "label": str(opt.get("title") or opt.get("const"))}
                    for opt in raw_opts
                    if isinstance(opt, dict) and opt.get("const") is not None
                ]
            elif isinstance(items.get("enum"), list):
                options = [{"value": str(v), "label": str(v)} for v in items["enum"]]
            else:
                raise ValueError("Expected MCP elicitation array choices.")
            field["type"] = "multiselect"
            field["options"] = options
            if isinstance(prop.get("default"), list):
                field["default"] = [str(v) for v in prop["default"]]
        else:
            raise ValueError(f"Unsupported MCP elicitation property type: {kind!r}")
        fields.append(field)

    description = "\n".join(filter(None, (f"MCP 服务：{server_name}", message)))
    form = normalize_interaction_schema(
        title=f"MCP 信息补充：{server_name}",
        description=description,
        fields=fields,
        confirm_label="提交",
    )
    return {**form, "kind": "codex_elicitation", "cancel_label": "拒绝"}, numeric_kinds


def build_interactive_elicitation_handler(
    *,
    graph_id: str,
    node_id: str,
    emit_notice: Callable[[dict[str, Any]], None] | None = None,
    is_alive: Callable[[], bool] | None = None,
    cancel_source: object = None,
    timeout_sec: float = 300.0,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Fail-closed WebUI bridge for Codex `mcpServer/elicitation/request`."""

    def handle(params: dict[str, Any]) -> dict[str, Any]:
        mode = str(params.get("mode") or ("url" if params.get("url") and not params.get("requestedSchema") else "form")).strip()
        try:
            schema, numeric_kinds = _elicitation_form_schema(params)
        except (ValueError, InteractionValidationError) as exc:
            logger.warning("Rejecting invalid Codex MCP elicitation request: %s", exc)
            return dict(_ELICITATION_DECLINE)

        item, status = _poll_interaction_dialog(
            schema=schema,
            graph_id=graph_id,
            node_id=node_id,
            timeout_sec=timeout_sec,
            timeout_message="Codex MCP elicitation timed out.",
            close_message="Codex MCP elicitation is no longer pending.",
            emit_notice=emit_notice,
            is_alive=is_alive,
            cancel_source=cancel_source,
        )
        if status in {"cancelled", "disconnected", "expired"}:
            return dict(_ELICITATION_CANCEL)
        if status != "submitted":
            return dict(_ELICITATION_DECLINE)
        resp = item.get("response")
        values = resp.get("values") if isinstance(resp, dict) else None
        if not isinstance(values, dict):
            return dict(_ELICITATION_DECLINE)
        if mode == "url":
            if values.get("confirm_url") is True:
                return {"action": "accept", "content": None, "_meta": None}
            return dict(_ELICITATION_DECLINE)
        req_fields = set(params.get("requestedSchema", {}).get("required", [])) if isinstance(params.get("requestedSchema"), dict) else set()
        coerced: dict[str, Any] = dict(values)
        for key in list(coerced.keys()):
            if key not in req_fields and coerced[key] == "":
                coerced.pop(key, None)
        for key, num_kind in numeric_kinds.items():
            raw_val = coerced.get(key)
            if raw_val in ("", None):
                coerced.pop(key, None)
                continue
            try:
                parsed_num = int(str(raw_val).strip()) if num_kind == "integer" else float(str(raw_val).strip())
                if isinstance(parsed_num, float) and not math.isfinite(parsed_num):
                    raise ValueError("non-finite float")
                coerced[key] = parsed_num
            except ValueError:
                logger.warning("Codex elicitation numeric field %r failed parsing", key)
                return dict(_ELICITATION_DECLINE)
        return {"action": "accept", "content": coerced, "_meta": None}

    return handle


def _extract_codex_questions(params: dict[str, Any]) -> list[dict[str, Any]]:
    raw_questions = params.get("questions")
    if not isinstance(raw_questions, list):
        return []
    parsed: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_questions[:MAX_QUESTION_FIELDS], 1):
        if not isinstance(entry, dict):
            continue
        question_text = str(entry.get("question") or "").strip()
        if not question_text:
            continue
        qid = str(entry.get("id") or f"q_{idx}").strip() or f"q_{idx}"
        raw_options = entry.get("options")
        options: list[str] = []
        if isinstance(raw_options, list):
            for opt in raw_options:
                if isinstance(opt, str) and opt.strip():
                    options.append(opt.strip())
                elif isinstance(opt, dict):
                    label = str(opt.get("label") or opt.get("value") or opt.get("text") or "").strip()
                    if label:
                        options.append(label)
        is_multi = bool(entry.get("is_multi_select") or entry.get("multiple") or entry.get("multiSelect"))
        parsed.append({"id": qid, "question": question_text, "options": options, "is_multi_select": is_multi})
    return parsed


def build_interactive_user_input_handler(
    *, graph_id: str, node_id: str, cwd: str = "", emit_notice: Callable[[dict[str, Any]], None] | None = None,
    is_alive: Callable[[], bool] | None = None, cancel_source: object = None, timeout_sec: float = 300.0,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Fail-closed WebUI bridge for Codex `item/tool/requestUserInput` / `requestUserInput`."""

    def handle(params: dict[str, Any]) -> dict[str, Any]:
        questions = _extract_codex_questions(params)
        if not questions:
            return {"answers": {}}
        default_response = build_default_question_response(questions)
        has_default = default_response is not None
        hint = "请回答以下问题后提交；点击取消将返回空回答，超时未选择将按默认选项自动继续。" if has_default else "请回答以下问题后提交；取消或超时将返回空回答。"
        desc = "\n".join(([f"工作目录：{cwd}"] if cwd else []) + [hint])
        schema = build_question_interaction_schema(
            questions, title="Codex 需要你的输入", description=desc,
            confirm_label="提交回答", cancel_label="取消", kind="codex_user_input",
        )
        default_response = build_default_question_response(questions, schema)
        timeout_extra = {"values": default_response["values"], "files": {}, "default_applied": True} if default_response is not None else None
        item, status = _poll_interaction_dialog(
            schema=schema, graph_id=graph_id, node_id=node_id, timeout_sec=timeout_sec,
            timeout_message="等待超时，已按默认选项自动继续执行。" if default_response is not None else "Codex user input request timed out.",
            close_message="Codex user input request is no longer pending.",
            emit_notice=emit_notice, is_alive=is_alive, cancel_source=cancel_source, timeout_response_extra=timeout_extra,
        )
        resp = item.get("response")
        if status == "expired" and default_response is not None and isinstance(resp, dict) and resp.get("default_applied") is True:
            values = default_response["values"]
        elif status == "submitted" and isinstance(resp, dict):
            values = resp.get("values")
        else:
            return {"answers": {}}
        if not isinstance(values, dict):
            return {"answers": {}}
        custom_note = str(values.get("custom_note") or "").strip()
        answers_map: dict[str, dict[str, list[str]]] = {}
        for idx, q in enumerate(questions, 1):
            raw_val = values.get(f"q_{idx}")
            options = q["options"]
            selected: list[str] = []
            if options:
                if q["is_multi_select"]:
                    for choice in (raw_val if isinstance(raw_val, list) else []):
                        if isinstance(choice, str) and choice.isdigit():
                            pos = int(choice)
                            if 1 <= pos <= len(options):
                                selected.append(options[pos - 1])
                    if custom_note and not selected:
                        selected.append(custom_note)
                else:
                    if raw_val == OTHER_OPTION_VALUE:
                        if custom_note:
                            selected.append(custom_note)
                    elif isinstance(raw_val, str) and raw_val.isdigit():
                        pos = int(raw_val)
                        if 1 <= pos <= len(options):
                            selected.append(options[pos - 1])
            else:
                text_ans = str(raw_val or "").strip()
                if text_ans:
                    selected.append(text_ans)
            if selected:
                answers_map[q["id"]] = {"answers": selected}
        return {"answers": answers_map}

    return handle


__all__ = [
    "build_interactive_elicitation_handler",
    "build_interactive_permissions_handler",
    "build_interactive_user_input_handler",
    "function_to_dynamic_tool",
]
