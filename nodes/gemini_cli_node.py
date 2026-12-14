"""Official @google/gemini-cli Harness node."""
from __future__ import annotations

from src.harness.config import (
    AUTH_MODE_SCHEMA,
    CLI_DEFAULTS,
    CLI_SCHEMA,
    CONNECT_AGENTPARK_MCP_SCHEMA,
    NATIVE_MODEL_SCHEMA,
)
from src.harness.node import HarnessNode


class Node(HarnessNode):
    live_user_input = True
    harness_id = "gemini_cli"
    provider_reasoning_options = False
    name = "Gemini CLI"
    description = (
        "Run Google Gemini CLI (@google/gemini-cli) using your local Google subscription login "
        "or an AgentPark Gemini Provider, with optional AgentPark Companion MCP integration."
    )
    config_defaults = {
        "auth_mode": "native",
        **CLI_DEFAULTS,
        "native_model": "",
        "approval_mode": "auto_edit",
        "connect_agentpark_mcp": False,
        "instruction": "",
    }
    config_schema = {
        "auth_mode": {**AUTH_MODE_SCHEMA, "default": "native"},
        **CLI_SCHEMA,
        "native_model": NATIVE_MODEL_SCHEMA,
        "approval_mode": {
            "type": "select",
            "label": "Gemini CLI 审批模式",
            "options": [
                {"value": "auto_edit", "label": "自动编辑（auto_edit）"},
                {"value": "yolo", "label": "全自动批准（yolo）"},
                {"value": "plan", "label": "只读规划（plan）"},
                {"value": "default", "label": "默认权限（default）"},
            ],
            "description": "后台无头执行建议选择 auto_edit 或 yolo；需交互确认的工具在 default 模式下会被安全拒绝。",
        },
        "connect_agentpark_mcp": CONNECT_AGENTPARK_MCP_SCHEMA,
        "instruction": {"type": "text", "label": "instruction"},
    }
