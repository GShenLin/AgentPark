"""Public capability and configuration contract for the Codex node."""

from nodes.codex_node.config import (
    CODEX_APPROVAL_POLICIES,
    CODEX_APPROVALS_REVIEWERS,
    CODEX_REASONING_EFFORTS,
    CODEX_REASONING_SUMMARIES,
    CODEX_SERVICE_TIERS,
    CODEX_WEB_SEARCH_MODES,
)
from src.provider_selection_schema import provider_selection_schema

CODEX_INPUT_CAPABILITIES = [
    "text",
    "resource:image",
    "resource:video",
    "resource:audio",
    "resource:doc",
    "resource:file",
    "resource:url",
    "structured",
    "meta",
]

CODEX_OUTPUT_CAPABILITIES = ["text", "structured", "tool_call", "meta"]

CODEX_CONFIG_DEFAULTS = {
    "provider_id": "",
    "model": "",
    "instruction": "",
    "codex_command": "codex",
    "sandbox": "danger-full-access",
    "approval_policy": "never",
    "approvals_reviewer": "",
    "reasoning_effort": "high",
    "reasoning_summary": "",
    "service_tier": "",
    "web_search": "disabled",
    "base_instructions": "",
    "isolated_dynamic_tools": False,
}

CODEX_CONFIG_SCHEMA = {
    **provider_selection_schema(),
    "instruction": {
        "type": "text",
        "label": "instruction",
        "description": "Persistent developer instructions passed to the real Codex thread.",
    },
    "codex_command": {
        "type": "text",
        "label": "Codex Command",
        "description": "Codex executable or codex.cmd path used to start app-server.",
    },
    "sandbox": {
        "type": "select",
        "label": "Sandbox",
        "options": [
            {"value": "danger-full-access", "label": "Full Access (danger-full-access)"},
            {"value": "workspace-write", "label": "workspace-write"},
            {"value": "read-only", "label": "read-only"},
        ],
        "description": "Native Codex sandbox. Full Access runs commands without a sandbox.",
    },
    "approval_policy": {
        "type": "select",
        "label": "Approval Policy",
        "options": [
            {"value": "never", "label": "Never (unattended)"},
            {"value": "on-request", "label": "On Request (interactive)"},
            {"value": "untrusted", "label": "Untrusted commands"},
        ],
        "description": "Controls when Codex requests approval before running commands or patches.",
    },
    "approvals_reviewer": {
        "type": "select",
        "label": "Approvals Reviewer",
        "options": [
            {"value": "", "label": "Runtime default"},
            {"value": "user", "label": "User (manual)"},
            {"value": "auto_review", "label": "Auto Review (Guardian)"},
        ],
        "description": "Selects who reviews approval requests when Approval Policy is not Never.",
    },
    "reasoning_effort": {
        "type": "select",
        "label": "reasoning_effort",
        "options": [
            {"value": value, "label": value}
            for value in CODEX_REASONING_EFFORTS
        ],
    },
    "reasoning_summary": {
        "type": "select",
        "label": "reasoning_summary",
        "options": [
            {"value": value, "label": "Runtime default" if not value else value}
            for value in CODEX_REASONING_SUMMARIES
        ],
    },
    "service_tier": {
        "type": "select",
        "label": "Service Tier",
        "options": [
            {"value": value, "label": "Runtime default" if not value else value}
            for value in CODEX_SERVICE_TIERS
        ],
    },
    "web_search": {
        "type": "select",
        "label": "web_search",
        "options": [
            {"value": value, "label": value}
            for value in CODEX_WEB_SEARCH_MODES
        ],
        "description": "Hosted web search is available only through a Responses Provider.",
    },
    "base_instructions": {
        "type": "text",
        "label": "Base Instructions",
        "description": "Explicit base system instructions (required when isolated_dynamic_tools is enabled).",
    },
    "isolated_dynamic_tools": {
        "type": "boolean",
        "label": "Isolated Dynamic Tools",
        "description": "Run ephemeral isolated turns with built-in shell/file/MCP tools disabled and only declared dynamic tools allowed.",
    },
}
