from __future__ import annotations

from importlib import import_module

from .contracts import HarnessAdapter, HarnessDescriptor


DESCRIPTORS = (
    HarnessDescriptor("codex", "Codex", "codex_node", "@openai/codex", "codex", "app-server",
                      "https://github.com/openai/codex", "persistent"),
    HarnessDescriptor("claude", "Claude Code", "claude_node", "@anthropic-ai/claude-code", "claude", "sdk",
                      "https://code.claude.com/docs/en/overview", "persistent"),
    HarnessDescriptor("openclaw", "OpenClaw", "openclaw_node", "openclaw", "openclaw", "gateway-websocket",
                      "https://docs.openclaw.ai/gateway/embedding", "persistent"),
    HarnessDescriptor("deepseek_harness", "DeepSeek Harness", "deepseek_harness_node", "@deepseek-ai/dsh", "dsh", "acp",
                      "https://github.com/deepseek-ai/deepseek-harness", "persistent", acp_args=("--profile", "acp")),
    HarnessDescriptor("minimax_code", "MiniMax Code", "minimax_code_node", "@minimax-ai/code", "mcode", "acp",
                      "https://github.com/MiniMax-AI/minimax-code", "persistent", acp_args=("acp",)),
    HarnessDescriptor("opencode", "OpenCode CLI", "opencode_node", "@opencode/cli", "opencode", "acp",
                      "https://opencode.ai/v2/docs/cli/acp/", "persistent", acp_args=("acp",)),
    HarnessDescriptor("antigravity", "Antigravity CLI", "antigravity_node", "Google Antigravity CLI", "agy", "stream-json",
                      "https://antigravity.google/docs/cli/headless/", "persistent", "antigravity-native",
                      acp_args=("acp", "--include-default-customizations=false")),
    HarnessDescriptor("gemini_cli", "Gemini CLI", "gemini_cli_node", "@google/gemini-cli", "gemini", "acp",
                      "https://github.com/google-gemini/gemini-cli", "persistent", acp_args=("--acp",)),
    HarnessDescriptor("pi", "Pi", "pi_node", "@earendil-works/pi-coding-agent", "pi", "json-stream",
                      "https://github.com/earendil-works/pi", "persistent"),
    HarnessDescriptor("hermes_agent", "Hermes Agent", "hermes_agent_node", "hermes-agent", "hermes", "python-sdk",
                      "https://github.com/NousResearch/hermes-agent", "persistent", "hermes-python"),
)
PROVIDER_HARNESS_NODE_TYPES = frozenset(item.node_type for item in DESCRIPTORS)
HARNESS_NODE_TYPES = PROVIDER_HARNESS_NODE_TYPES | {"acp_agent_node"}
# These installations share one canvas node; they are not standalone adapters.
ACP_INSTALLATIONS = tuple(
    HarnessDescriptor(key, name, "acp_agent_node", package, command, "acp", homepage, "persistent", acp_args=args)
    for key, name, package, command, homepage, args in (
        ("qwen_code", "Qwen Code", "@qwen-code/qwen-code", "qwen", "https://github.com/QwenLM/qwen-code", ("--acp",)),
        ("kimi_cli", "Kimi Code CLI", "@moonshot-ai/kimi-code", "kimi", "https://github.com/MoonshotAI/kimi-code", ("acp",)),
        ("codex_acp", "Codex ACP adapter", "@agentclientprotocol/codex-acp", "codex-acp", "https://github.com/agentclientprotocol/codex-acp", ()),
        ("claude_acp", "Claude Agent ACP adapter", "@agentclientprotocol/claude-agent-acp", "claude-agent-acp", "https://github.com/agentclientprotocol/claude-agent-acp", ()),
    )
)
# Official provider CLIs managed under Model Provider -> Accounts rather than standalone canvas nodes.
PROVIDER_CLI_INSTALLATIONS = tuple(
    HarnessDescriptor(key, name, "provider_account_cli", package, command, "cli", homepage, "none")
    for key, name, package, command, homepage in (
        ("ark_cli", "火山方舟 Ark CLI", "@volcengine/ark-cli", "arkcli", "https://github.com/volcengine/ark-cli"),
        ("doubao_cli", "豆包 CLI", "@bytedance/doubao-cli", "doubao", "https://www.npmjs.com/package/@bytedance/doubao-cli"),
    )
) + (
    HarnessDescriptor("workbuddy_cli", "WorkBuddy Code CLI", "provider_account_cli",
                      "@tencent-ai/codebuddy-code", "codebuddy", "acp",
                      "https://www.workbuddy.ai/docs/zh/cli/README", "persistent", acp_args=("--acp",)),
)
INSTALLATIONS = DESCRIPTORS + ACP_INSTALLATIONS + PROVIDER_CLI_INSTALLATIONS
# A runtime supplied by AgentPark participates in process management, but
# has no independently installable package in Settings.
AGENTPARK_ACP = HarnessDescriptor(
    "agentpark", "AgentPark Agent", "acp_agent_node", "", "agentpark", "acp", "", "persistent",
    installation="builtin", acp_args=(),
)
# Kit ships as a standalone binary. Discover it on PATH, outside the package manager.
KIT_ACP = HarnessDescriptor(
    "kit", "Kit", "acp_agent_node", "", "kit", "acp", "https://github.com/speakeasy-api/kit", "persistent",
    installation="external", acp_args=("acp",),
)
UNMANAGED_INSTALLATIONS = frozenset({"builtin", "external"})
RUNTIMES = (AGENTPARK_ACP, *INSTALLATIONS, KIT_ACP)
_DESCRIPTORS = {item.id: item for item in RUNTIMES}


def descriptor(harness_id: str) -> HarnessDescriptor:
    try:
        return _DESCRIPTORS[harness_id]
    except KeyError as exc:
        raise ValueError(f"Unknown Harness: {harness_id}") from exc


def require_installable(harness_id: str) -> None:
    spec = descriptor(harness_id)
    if spec.installation == "external":
        raise ValueError(f"{spec.name} is managed outside AgentPark. Install it on PATH.")
    if spec.installation == "builtin":
        raise ValueError(f"{spec.name} is built into AgentPark and cannot be installed, upgraded or uninstalled separately.")


def create_adapter(harness_id: str) -> HarnessAdapter:
    if harness_id != "acp_agent":
        descriptor(harness_id)
    module = import_module(f"src.harness.adapters.{harness_id}")
    return module.Adapter()
