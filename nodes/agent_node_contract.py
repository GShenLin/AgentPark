"""Static capabilities and configuration contract for the Agent node."""

from nodes.agent_audio_schema import AUDIO_CONFIG_DEFAULTS, AUDIO_CONFIG_SCHEMA
from nodes.agent_generation_schema import GENERATION_CONFIG_DEFAULTS, GENERATION_CONFIG_SCHEMA
from nodes.agent_image_generation_schema import IMAGE_CONFIG_DEFAULTS, IMAGE_CONFIG_SCHEMA
from nodes.agent_voice_schema import VOICE_CONFIG_SCHEMA
from src.voice_settings import NODE_VOICE_DEFAULTS
from src.provider_selection_schema import provider_selection_schema


AGENT_INPUT_CAPABILITIES = [
    "text", "resource:image", "resource:video", "resource:audio", "resource:doc",
    "resource:file", "resource:url", "structured", "meta",
]

AGENT_OUTPUT_CAPABILITIES = [
    "text", "resource:image", "resource:video", "resource:audio", "structured", "tool_call", "meta",
]

AGENT_CONFIG_DEFAULTS = {
    "provider_id": "",
    "model": "",
    "instruction": "",
    "system_prompt": "",
    "collaboration_mode": "default",
    "plugins": [],
    "tools": [],
    "mcp_servers": [],
    "skills": [],
    "knowledge_ids": [],
    "web_search": "disabled",
    "thinking": "disabled",
    "reasoning_effort": "high",
    "reasoning_summary": "",
    **IMAGE_CONFIG_DEFAULTS,
    **GENERATION_CONFIG_DEFAULTS,
    **AUDIO_CONFIG_DEFAULTS,
    **NODE_VOICE_DEFAULTS,
}

AGENT_CONFIG_SCHEMA = {
    **provider_selection_schema(),
    "instruction": {"type": "text", "label": "instruction"},
    "system_prompt": {"type": "text", "label": "system_prompt"},
    "collaboration_mode": {
        "type": "select",
        "label": "collaboration_mode",
        "options": [{"value": value, "label": value} for value in ("default", "plan")],
    },
    "plugins": {"type": "multiselect", "label": "plugins", "options": []},
    "tools": {"type": "multiselect", "label": "tools", "options": []},
    "mcp_servers": {"type": "multiselect", "label": "mcp_servers", "options": []},
    "skills": {"type": "multiselect", "label": "skills", "options": []},
    "knowledge_ids": {"type": "multiselect", "label": "Knowledge", "options": [],
                      "description": "选择此智能体额外使用的知识库，与 Graph 和所属 Group 的勾选合并去重。有效选择非空时自动启用 Knowledge；清空此处不会取消上层继承，下次执行生效。"},
    "web_search": {"type": "text", "label": "web_search"},
    "thinking": {"type": "text", "label": "thinking"},
    "reasoning_effort": {
        "type": "select",
        "label": "reasoning_effort",
        "options": [
            {"value": value, "label": "None" if value == "none" else value}
            for value in ("none", "minimal", "low", "medium", "high", "xhigh", "max")
        ],
    },
    "reasoning_summary": {
        "type": "select",
        "label": "reasoning_summary",
        "options": [
            {"value": value, "label": "provider default" if not value else value}
            for value in ("", "auto", "concise", "detailed", "disabled")
        ],
    },
    **IMAGE_CONFIG_SCHEMA,
    **GENERATION_CONFIG_SCHEMA,
    **AUDIO_CONFIG_SCHEMA,
    **VOICE_CONFIG_SCHEMA,
}
