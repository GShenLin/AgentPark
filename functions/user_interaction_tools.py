from __future__ import annotations

import json
import uuid
from typing import Any

from src.tool.tool_json_response import tool_json_payload
from src.tool.tool_event_protocol import RuntimeNoticeEvent
from src.user_interaction_notice import interaction_notice
from src.user_interaction_questions import (
    build_question_interaction_schema,
    format_question_answers,
    normalize_question_items,
)
from src.user_interaction_schema import normalize_interaction_schema
from src.user_interaction_store import (
    close_pending_interaction,
    create_interaction_request,
    wait_for_interaction_response,
)


def tips(message: str, title: str = "提示", agent: object | None = None) -> str:
    try:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message must be a non-empty string")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        callback = getattr(agent, "tool_event_callback", None)
        if not callable(callback):
            raise RuntimeError("Tips requires an active WebUI event channel")
        tip_id = uuid.uuid4().hex
        callback(RuntimeNoticeEvent(
            message=json.dumps(
                {"tip_id": tip_id, "title": title.strip(), "message": message.strip()},
                ensure_ascii=False,
            ),
            source="user_interaction",
            stage="user_tip",
            name="tips",
        ).to_payload())
    except Exception as exc:
        return tool_json_payload({"status": "error", "tool": "tips", "error": f"{type(exc).__name__}: {exc}"})
    return tool_json_payload({"status": "sent", "tool": "tips", "tip_id": tip_id})


tips_declaration = {
    "type": "function",
    "function": {
        "name": "tips",
        "description": "Show a brief WebUI notification using the work-persisted alert channel; returns immediately without requesting input.",
        "parameters": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "minLength": 1, "description": "Notification text."},
                "title": {"type": "string", "minLength": 1, "default": "提示"},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
    },
}


def ask_user(
    title: str,
    description: str = "",
    fields: list[dict[str, Any]] | None = None,
    questions: list[dict[str, Any]] | None = None,
    confirm_label: str = "确认",
    cancel_label: str = "",
    timeout_sec: int = 600,
    agent: object | None = None,
) -> str:
    request = None
    normalized_questions: list[dict[str, Any]] = []
    try:
        if not callable(getattr(agent, "tool_event_callback", None)):
            raise RuntimeError("ask_user requires an active WebUI event channel")
        if fields is not None and questions is not None:
            raise ValueError("Pass either fields or questions to ask_user, not both")
        if questions is not None:
            normalized_questions = normalize_question_items(questions, strict=True)
            schema = build_question_interaction_schema(
                normalized_questions,
                title=title,
                description=description or "提交后将立即继续执行；也可以点击取消或直接在对话中回复。",
                confirm_label=confirm_label or "提交回答",
                cancel_label=cancel_label or "稍后在对话中回复",
                kind="ask_user_questions",
            )
        else:
            schema = normalize_interaction_schema(
                title=title,
                description=description,
                fields=fields,
                confirm_label=confirm_label,
            )
            if isinstance(cancel_label, str) and cancel_label.strip():
                schema["cancel_label"] = cancel_label.strip()[:80]
        host = getattr(agent, "_agentpark_host", None)
        if host is not None:
            completed = host.interact(schema)
        else:
            request = create_interaction_request(schema=schema, timeout_sec=timeout_sec, agent=agent)
            _emit_interaction_notice(agent, request, stage="user_interaction_created")
            completed = wait_for_interaction_response(request["id"], timeout_sec=request["timeout_sec"], agent=agent)
            _emit_interaction_notice(
                agent,
                {**request, **completed},
                stage=f"user_interaction_{str(completed.get('status') or 'closed').strip().lower()}",
            )
    except Exception as exc:
        if request is not None:
            close_pending_interaction(request["id"], f"交互请求执行失败：{exc}")
        return tool_json_payload({"status": "error", "tool": "ask_user", "error": f"{type(exc).__name__}: {exc}"})

    if completed.get("interrupted_by_chat"):
        return tool_json_payload({
            "status": "replied_in_chat",
            "tool": "ask_user",
            "request_id": completed.get("id"),
            "chat_messages": completed.get("chat_messages", []),
            "message": "User replied directly in chat while the dialog was open; the dialog was closed automatically. Continue based on chat_messages.",
        })

    status = str(completed.get("status") or "").strip().lower()
    response = completed.get("response") if isinstance(completed.get("response"), dict) else {}
    payload: dict[str, Any] = {
        "status": "completed" if status == "submitted" else status or "error",
        "tool": "ask_user",
        "request_id": completed.get("id"),
        "values": response.get("values", {}),
        "files": response.get("files", {}),
        "response": response,
    }
    if status == "submitted" and normalized_questions:
        answer_summary, answers = format_question_answers(normalized_questions, response)
        payload["answers"] = answers
        payload["answer_summary"] = answer_summary
    if status != "submitted":
        payload["error"] = str(response.get("error") or f"interaction {status or 'failed'}")
        if status == "cancelled":
            payload["hint"] = (
                "User dismissed the dialog. If input is still needed, briefly present the options in your "
                "message so the user can answer directly in chat."
            )
    return tool_json_payload(payload)


def _emit_interaction_notice(agent: object | None, request: dict, *, stage: str) -> None:
    callback = getattr(agent, "tool_event_callback", None)
    if not callable(callback):
        return
    callback(interaction_notice(request, stage))


ask_user.tool_timeout_seconds = 0


ask_user_declaration = {
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": (
            "Ask the user for clarification, choices, confirmation, or files using AgentPark's interactive dialog. "
            "Opens an independent desktop widget on supported local desktops or an in-browser dialog on remote clients. "
            "Prefer the lightweight `questions` parameter for quick single/multi-choice design clarifications "
            "(it automatically adds numbering, pre-selects '(Recommended)' options, and includes an 'Other' + custom note box); "
            "use `fields` when you need custom form layouts or file uploads. "
            "If the user replies directly in chat while the dialog is open, the dialog closes automatically and returns "
            "`status: 'replied_in_chat'` with `chat_messages`. "
            "At timeout_sec the call reports a running task; continue with wait_tool_task and do not open a duplicate dialog."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Dialog title shown to the user."},
                "description": {"type": "string", "description": "Short explanation of what information is needed."},
                "confirm_label": {"type": "string", "description": "Confirm button label.", "default": "确认"},
                "cancel_label": {"type": "string", "description": "Optional cancel button label."},
                "timeout_sec": {
                    "type": "integer",
                    "description": "Seconds before reporting pending input to the model; does not expire the dialog. Default 600, max 3600.",
                    "default": 600,
                    "minimum": 1,
                    "maximum": 3600,
                },
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 19,
                    "description": (
                        "Lightweight shorthand for multiple-choice or short-answer questions (mutually exclusive with `fields`). "
                        "Put a recommended choice first prefixed with '(Recommended)'; numbering and an 'Other' note field are added automatically."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string", "description": "Question prompt shown to the user."},
                            "options": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional answer choices; omit for free-text response.",
                            },
                            "is_multi_select": {
                                "type": "boolean",
                                "default": False,
                                "description": "Allow selecting multiple options.",
                            },
                        },
                        "required": ["question"],
                    },
                },
                "fields": {
                    "type": "array",
                    "maxItems": 20,
                    "description": "UI fields to render: text, textarea, select, multiselect, checkbox, file.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "Stable field id used as the response key."},
                            "type": {
                                "type": "string",
                                "enum": ["text", "textarea", "select", "multiselect", "checkbox", "file"],
                            },
                            "label": {"type": "string"},
                            "description": {"type": "string"},
                            "placeholder": {"type": "string"},
                            "required": {"type": "boolean", "default": False},
                            "default": {"description": "Default value for text, textarea, select, multiselect, or checkbox."},
                            "options": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 100,
                                "description": "Required for select and multiselect fields.",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "value": {"type": "string"},
                                        "label": {"type": "string"},
                                        "disabled": {"type": "boolean"},
                                    },
                                    "required": ["value"],
                                },
                            },
                            "accept": {"type": "string", "description": "Accepted file types for file fields, for example image/*,.pdf."},
                            "multiple": {"type": "boolean", "description": "Allow multiple files for file fields."},
                        },
                        "required": ["id", "type", "label"],
                    },
                },
            },
            "required": ["title"],
        },
    },
}
