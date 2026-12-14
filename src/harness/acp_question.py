"""ACP user-question dialog bridge built on AgentPark durable interactions."""
from __future__ import annotations

import time
from typing import Any

from src.runtime_cancellation import raise_if_cancel_requested
from src.user_interaction_notice import interaction_notice
from src.user_interaction_questions import (
    MAX_QUESTION_FIELDS,
    OTHER_OPTION_VALUE,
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
        if not isinstance(info, dict):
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

    def __init__(self, request, events, alive):
        self.request = request
        self.events = events
        self.alive = alive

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
                raise_if_cancel_requested(req.cancel_source)
                if not self.alive():
                    raise RuntimeError("ACP runtime exited while waiting for user answer.")
                if interrupted():
                    return None
                item = read_interaction_request(item["id"])
                if time.monotonic() >= deadline:
                    item = close_pending_interaction(
                        item["id"],
                        "ACP question dialog timed out; reply in chat to continue.",
                        status="expired",
                    )
                    return None
                if item["status"] != "pending":
                    if item["status"] != "submitted":
                        return None
                    answer = format_acp_question_answer(questions, item.get("response") or {})
                    return answer or None
                time.sleep(0.15)
        finally:
            if item["status"] == "pending":
                item = close_pending_interaction(item["id"], "ACP question dialog is no longer pending.")
            self.events.emit(interaction_notice(item, "user_interaction_" + item["status"]))


__all__ = [
    "MAX_QUESTION_FIELDS",
    "OTHER_OPTION_VALUE",
    "NodeQuestion",
    "build_acp_question_schema",
    "extract_acp_questions",
    "format_acp_question_answer",
]
