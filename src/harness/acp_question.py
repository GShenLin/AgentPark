"""ACP user-question dialog bridge built on AgentPark durable interactions."""
from __future__ import annotations

import time
from typing import Any

from src.harness.contracts import HarnessDetachRequested
from src.runtime_cancellation import raise_if_cancel_requested
from src.user_interaction_schema import (
    InteractionValidationError,
    normalize_interaction_schema,
    validate_interaction_response,
)
from src.user_interaction_notice import interaction_notice
from src.user_interaction_questions import (
    MAX_QUESTION_FIELDS,
    OTHER_OPTION_VALUE,
    build_default_question_response,
    build_question_interaction_schema,
    format_question_answers,
    normalize_question_items,
)
from src.user_interaction_store import close_pending_interaction, create_node_interaction, read_interaction_request


def extract_acp_questions(suspended_tools: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = []
    if not isinstance(suspended_tools, dict):
        return questions
    for info in suspended_tools.values():
        if not isinstance(info, dict) or info.get("background") is True:
            continue
        arguments = info.get("arguments")
        if not isinstance(arguments, dict):
            continue
        questions.extend(normalize_question_items(arguments.get("questions"), strict=False))
    return questions


def build_acp_question_schema(
    questions: list[dict[str, Any]],
    *,
    target_label: str = "",
    cwd: str = "",
) -> dict[str, Any]:
    description_lines: list[str] = []
    if target_label:
        description_lines.append(f"目标：{target_label}")
    if cwd:
        description_lines.append(f"工作目录：{cwd}")
    if build_default_question_response(questions) is not None:
        description_lines.append("提交后将自动发送给 Agent 继续执行；点击取消可在对话中手动回复；超时未选择将按默认选项自动继续。")
    else:
        description_lines.append("提交后将自动发送给 Agent 继续执行；点击取消可在对话中手动回复。")
    if len(questions) > MAX_QUESTION_FIELDS:
        description_lines.append(f"注意：共 {len(questions)} 个问题，当前弹窗展示前 {MAX_QUESTION_FIELDS} 个。")
    return build_question_interaction_schema(
        questions,
        title="Agent 需要你的确认",
        description="\n".join(description_lines),
        confirm_label="提交回答",
        cancel_label="稍后在对话中回复",
        kind="acp_question",
    )


def format_acp_question_answer(questions: list[dict[str, Any]], response: dict[str, Any]) -> str:
    summary, _ = format_question_answers(questions, response)
    return summary


class NodeQuestion:
    timeout = 300

    def __init__(self, request, events, alive, detach_source=None, check_transport=None):
        self.request = request
        self.events = events
        self.alive = alive
        self.detach_source = detach_source
        self.check_transport = check_transport

    def __call__(self, suspended_tools: dict[str, dict[str, Any]], interrupted, assistant_text: str = "") -> str | None:
        questions = extract_acp_questions(suspended_tools)
        if not questions:
            return None
        req = self.request
        target_label = req.acp_config[0] if isinstance(getattr(req, "acp_config", None), tuple) and req.acp_config else ""
        schema = build_acp_question_schema(
            questions,
            target_label=target_label,
            cwd=str(getattr(req, "cwd", "") or ""),
        )
        default_response = build_default_question_response(questions, schema)
        timeout_message = (
            "等待超时，已按默认选项自动继续执行。"
            if default_response is not None
            else "ACP question dialog timed out; reply in chat to continue."
        )
        timeout_extra = (
            {"values": default_response["values"], "files": {}, "default_applied": True}
            if default_response is not None
            else None
        )
        item = self._wait(
            schema,
            interrupted,
            timeout_message=timeout_message,
            timeout_response_extra=timeout_extra,
        )
        if item is None:
            return None
        if item["status"] == "submitted":
            answer = format_acp_question_answer(questions, item["response"])
            return answer or None
        if (
            item["status"] == "expired"
            and default_response is not None
            and isinstance(item.get("response"), dict)
            and item["response"].get("default_applied") is True
        ):
            answer = format_acp_question_answer(questions, default_response)
            if answer:
                return f"等待用户选择超时，以下按默认选项继续：\n\n{answer}"
        return None

    def elicit(self, params: dict, interrupted) -> dict:
        schema = _agentpark_form(params)
        default_values = _default_form_values(schema)
        timeout_message = (
            "等待超时，已按默认选项自动继续执行。"
            if default_values is not None
            else "ACP question dialog timed out; reply in chat to continue."
        )
        timeout_extra = (
            {"values": default_values, "files": {}, "default_applied": True}
            if default_values is not None
            else None
        )
        item = self._wait(
            schema,
            interrupted,
            timeout_message=timeout_message,
            timeout_response_extra=timeout_extra,
        )
        if item is None:
            return {"action": "cancel"}
        if item["status"] == "submitted":
            return {"action": "accept", "content": item["response"]["values"]}
        if (
            item["status"] == "expired"
            and default_values is not None
            and isinstance(item.get("response"), dict)
            and item["response"].get("default_applied") is True
        ):
            return {"action": "accept", "content": default_values}
        if item["status"] == "expired":
            return {"action": "cancel"}
        return {"action": "decline"}

    def _wait(
        self,
        schema: dict,
        interrupted,
        *,
        timeout_message: str = "ACP question dialog timed out; reply in chat to continue.",
        timeout_response_extra: dict[str, Any] | None = None,
    ) -> dict | None:
        req = self.request
        item = create_node_interaction(
            schema=schema,
            timeout_sec=self.timeout,
            graph_id=req.graph_id,
            node_id=req.node_instance_id,
            node_name=req.node_instance_id,
        )
        deadline = time.monotonic() + self.timeout
        try:
            self.events.emit(interaction_notice(item, "user_interaction_created"))
            while True:
                if self.detach_source is not None and self.detach_source.is_set():
                    raise HarnessDetachRequested("Control-plane detach requested while waiting for user answer.")
                raise_if_cancel_requested(req.cancel_source)
                if self.check_transport is not None:
                    self.check_transport()
                if not self.alive():
                    raise RuntimeError("ACP runtime exited while waiting for user answer.")
                if interrupted():
                    return None
                item = read_interaction_request(item["id"])
                if item["status"] != "pending":
                    return item
                if time.monotonic() >= deadline:
                    close_kwargs: dict[str, Any] = {"status": "expired"}
                    if timeout_response_extra is not None:
                        close_kwargs["response_extra"] = timeout_response_extra
                    item = close_pending_interaction(
                        item["id"],
                        timeout_message,
                        **close_kwargs,
                    )
                    return item
                time.sleep(0.15)
        finally:
            if item["status"] == "pending":
                item = close_pending_interaction(item["id"], "ACP question dialog is no longer pending.")
            self.events.emit(interaction_notice(item, "user_interaction_" + item["status"]))


def _default_form_values(schema: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve valid default values for an ACP form; return None if any required field lacks a safe default."""
    fields = schema.get("fields")
    if not isinstance(fields, list) or not fields:
        return None
    values: dict[str, Any] = {}
    has_explicit_or_choice_default = False
    for field in fields:
        if not isinstance(field, dict):
            return None
        field_id = field["id"]
        kind = field["type"]
        if kind == "file":
            if field.get("required"):
                return None
            continue
        if "default" in field:
            values[field_id] = field["default"]
            has_explicit_or_choice_default = True
            continue
        if kind == "select":
            enabled = [
                opt["value"]
                for opt in field.get("options", [])
                if not opt.get("disabled") and opt.get("value") != OTHER_OPTION_VALUE
            ]
            if enabled:
                values[field_id] = enabled[0]
                has_explicit_or_choice_default = True
            else:
                values[field_id] = ""
        elif kind == "multiselect":
            enabled = [opt["value"] for opt in field.get("options", []) if not opt.get("disabled")]
            if field.get("required") and enabled:
                values[field_id] = [enabled[0]]
                has_explicit_or_choice_default = True
            else:
                values[field_id] = []
        elif kind == "checkbox":
            values[field_id] = False
        else:
            values[field_id] = ""
    if not has_explicit_or_choice_default:
        return None
    try:
        validated = validate_interaction_response(schema, {"values": values, "files": {}})
    except InteractionValidationError:
        return None
    return validated["values"]


def _agentpark_form(params: dict) -> dict:
    """Recover the native Agent's form subset without formatting answers as chat."""
    schema = params.get("requestedSchema")
    if params.get("mode") != "form" or not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("Expected an ACP form with an object schema.")
    properties = schema.get("properties")
    required = schema.get("required", [])
    if not isinstance(properties, dict) or not properties or not isinstance(required, list) or not all(
        isinstance(key, str) and key in properties for key in required
    ):
        raise ValueError("Invalid ACP form properties or required field names.")
    fields = []
    for key, prop in properties.items():
        if not isinstance(prop, dict):
            raise ValueError("Expected an ACP form property.")
        field = {"id": key, "label": prop.get("title", key), "description": prop.get("description", ""),
                 "required": key in required}
        if "default" in prop:
            field["default"] = prop["default"]
        kind = prop.get("type")
        if kind == "string" and "oneOf" not in prop:
            field["type"] = "textarea"
        elif kind == "boolean":
            field["type"] = "checkbox"
        elif kind in ("array", "string"):
            multiple = kind == "array"
            items = prop.get("items")
            if multiple and not isinstance(items, dict):
                raise ValueError("Missing ACP form array items.")
            options = items.get("anyOf") if multiple else prop.get("oneOf")
            if not isinstance(options, list) or not all(isinstance(item, dict) for item in options):
                raise ValueError("Expected an ACP form choice list.")
            field["type"] = "multiselect" if multiple else "select"
            field["options"] = [{"value": item.get("const"), "label": item.get("title")} for item in options]
        else:
            raise ValueError("Unsupported ACP form property type.")
        fields.append(field)
    form = normalize_interaction_schema(title="AgentPark Agent", description=params.get("message"),
                                        fields=fields, confirm_label="提交回答")
    return {**form, "kind": "acp_question", "cancel_label": "拒绝"}


__all__ = [
    "MAX_QUESTION_FIELDS",
    "OTHER_OPTION_VALUE",
    "NodeQuestion",
    "build_acp_question_schema",
    "extract_acp_questions",
    "format_acp_question_answer",
]
