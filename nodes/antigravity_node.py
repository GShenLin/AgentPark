from src.harness.adapters.antigravity_models import discover_antigravity_models
from src.harness.node import HarnessNode
from src.harness.config import (
    AUTH_MODE_SCHEMA,
    CLI_DEFAULTS,
    CLI_SCHEMA,
    CONNECT_AGENTPARK_MCP_SCHEMA,
    REASONING_SCHEMA,
)

_NATIVE_MODEL_CLI_DESC = "从本机 agy models 读取的 Antigravity 可选模型；选择“CLI 默认模型”或留空将使用 CLI 默认配置。"


class Node(HarnessNode):
    # The public stream-json protocol executes a full turn per user frame;
    # it exposes no steering or cancellation frame. Keep host inputs queued.
    live_user_input = False
    harness_id = "antigravity"
    provider_reasoning_options = True
    name = "Antigravity CLI"
    description = ("Run Antigravity with either an AgentPark Provider or your local Google / Antigravity subscription login. "
                   "The native stream-json protocol queues new input until the current turn completes.")
    config_defaults = {
        "auth_mode": "provider",
        **CLI_DEFAULTS,
        "native_model": "",
        "native_mode": "",
        "reasoning_effort": "",
        "native_auto_approve": False,
        "connect_agentpark_mcp": False,
        "instruction": "",
    }
    config_schema = {
        "auth_mode": {**AUTH_MODE_SCHEMA, "default": "provider"},
        **CLI_SCHEMA,
        "native_model": {
            "type": "select",
            "label": "Antigravity 模型",
            "options": [{"value": "", "label": "CLI 默认模型"}],
            "description": _NATIVE_MODEL_CLI_DESC,
            "visible_when": {"field": "auth_mode", "equals": "native"},
        },
        "reasoning_effort": REASONING_SCHEMA,
        "native_mode": {"type": "select", "label": "Antigravity 执行模式", "options": [
            {"value": "", "label": "原生默认权限"}, {"value": "plan", "label": "规划（plan）"},
            {"value": "accept-edits", "label": "允许编辑（accept-edits）"}],
            "description": "允许编辑模式不自动批准终端命令。未开启自动批准时，后台执行遵守原生权限规则，需要交互授权的操作将显示失败。"},
        "native_auto_approve": {"type": "boolean", "label": "自动批准所有工具",
            "description": "仅对这个智能体的执行生效。开启后自动批准命令、文件写入等全部工具操作，无需交互确认；关闭后遵守 Antigravity 原生权限规则。"},
        "connect_agentpark_mcp": CONNECT_AGENTPARK_MCP_SCHEMA,
        "instruction": {"type": "text", "label": "instruction"},
    }

    def get_config_schema(self, context: dict | None = None) -> dict:
        schema = super().get_config_schema(context)
        current_model = str((context or {}).get("native_model") or "").strip()
        field = dict(schema["native_model"])
        options = list(field["options"])
        try:
            options.extend(discover_antigravity_models())
        except (OSError, RuntimeError, ValueError) as exc:
            field["description"] = f"无法获取 Antigravity 模型列表：{exc}"
        if current_model and not any(item["value"] == current_model for item in options):
            options.append({"value": current_model, "label": f"{current_model}（已保存）"})
        schema["native_model"] = {**field, "options": options}
        return schema
