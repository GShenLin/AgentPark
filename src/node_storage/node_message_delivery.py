"""User-message delivery contract shared by admission, queue controls and runners.

Queue state belongs to the existing runtime store. Only explicitly released
messages enter a running turn; adapters retain ownership of native semantics.
"""
from copy import deepcopy
from uuid import uuid4

from .node_execution_context import resolve_node_storage_paths
from .node_session_store import session_id_for_item


GROUP_TASK_SOURCES = frozenset({"group_task", "group_task_feedback", "group_task_help"})


IMMEDIATE_MODES = {
    "agent_node": ("steer", "在下一次模型调用前加入当前任务，不中断正在执行的工具。"),
    "codex_node": ("steer", "通过原生引导接口补充当前任务。"),
    "pi_node": ("steer", "通过原生引导接口补充当前任务。"),
    "openclaw_node": ("steer", "通过原生引导接口补充当前任务。"),
    "hermes_agent_node": ("redirect", "调整当前任务；模型请求可重新发起，正在执行的工具会保留。"),
    "claude_node": ("interrupt", "中断当前轮，确认结束后在同一会话处理这条消息。"),
    "deepseek_harness_node": ("interrupt", "取消当前轮，确认结束后在同一会话处理这条消息。"),
    "minimax_code_node": ("interrupt", "取消当前轮，确认结束后在同一会话处理这条消息。"),
    "opencode_node": ("interrupt", "取消当前轮，确认结束后在同一会话处理这条消息。"),
    "gemini_cli_node": ("interrupt", "取消当前轮，确认结束后在同一会话处理这条消息。"),
    "acp_agent_node": ("interrupt", "取消当前轮，确认结束后在同一会话处理这条消息。"),
}


ACP_STEER_MODE = ("steer", "通过原生 ACP 引导接口注入当前任务，不中断当前轮。")


def delivery_capability(config: dict, *, acp_steering_supported: bool = False) -> dict:
    if config.get("type_id") == "acp_agent_node" and acp_steering_supported:
        mode, description = ACP_STEER_MODE
        return {"mode": mode, "description": description}
    mode, description = IMMEDIATE_MODES.get(config.get("type_id"), (
        "unsupported", "此智能体不支持运行中投递；消息将在当前任务结束后依次发送。"))
    return {"mode": mode, "description": description}


def prepare_queued_message(item: dict) -> None:
    """An admitted user message is mutable until released or claimed by a runner."""
    item["delivery"] = "queue"
    item["queue_id"] = uuid4().hex
    item["payload"]["id"] = item["queue_id"]
    item["queue_revision"] = 1


def queue_projection(item: dict) -> dict:
    return {"id": item["queue_id"], "revision": item["queue_revision"],
            "delivery": item["delivery"], "message": deepcopy(item["payload"])}


def delivery_owns_input_persistence(item: dict) -> bool:
    """Whether the delivery layer commits the input before node execution."""
    # A recovered delegation keeps its original envelope ID across restarts.
    source = item.get("source")
    return ("queue_id" in item or source == "cron" or source in GROUP_TASK_SOURCES
            or (source == "group_notice" and bool(item.get("group_chat_id"))))


def persist_delivered_message(config_path: str, item: dict) -> bool:
    """Return whether delivery committed a new, readable conversation entry."""
    if delivery_owns_input_persistence(item):
        from .node_memory_store import append_node_memory_entry_once
        paths = resolve_node_storage_paths(config_path, session_id_for_item(item))
        return append_node_memory_entry_once(paths["memory_path"], paths["messages_path"], "user", item["payload"])
    return False
