from __future__ import annotations

from dataclasses import dataclass
import ntpath
import os
from pathlib import Path
import posixpath
from typing import Callable

from src.node_storage.node_config_service import read_node_config_optional
from src.remote_workspace.routing import remote_workspace_enabled
from .contracts import HarnessContext
from .provider_binding import ProviderBinding
from .session_state import resolve_state_directory


CLI_DEFAULTS = {"provider_id": "", "model": "", "instruction": ""}
CLI_SCHEMA = {
    "provider_id": {"type": "select", "label": "provider_id", "options": []},
    "model": {"type": "select", "label": "model", "options": []},
    "instruction": {"type": "text", "label": "instruction"},
}
REASONING_SCHEMA = {"type": "select", "label": "推理强度", "options": [],
                    "description": "选择当前 Provider 支持的推理强度；留空使用运行时默认值。"}
NATIVE_AUTH_HARNESSES = frozenset({"antigravity", "gemini_cli", "acp_agent"})
AUTH_MODE_SCHEMA = {
    "type": "select",
    "label": "认证与计费来源",
    "options": [
        {"value": "provider", "label": "AgentPark 模型提供商（Provider）"},
        {"value": "native", "label": "CLI 原生登录（订阅额度 / 本机账号）"},
    ],
    "description": "选择使用 AgentPark 中配置的模型提供商，还是直接使用该 CLI 本机已登录账号与订阅额度。",
}
NATIVE_MODEL_SCHEMA = {
    "type": "text",
    "label": "原生模型名（可选）",
    "description": "仅在“CLI 原生登录”模式下生效；留空使用 CLI 默认模型。",
    "visible_when": {"field": "auth_mode", "equals": "native"},
}
CONNECT_AGENTPARK_MCP_SCHEMA = {
    "type": "boolean",
    "label": "连接 AgentPark Companion MCP",
    "description": "向当前节点注入 AgentPark 本地 Companion MCP，使外部 CLI 可调用知识库、节点编排与工作区状态工具。",
}


@dataclass(frozen=True)
class CliRunRequest:
    binding: ProviderBinding | None
    cwd: str
    instruction: str
    state_dir: Path
    cancel_source: object
    reasoning_effort: str = ""
    permission_mode: str = "auto"
    consume_user_inputs: Callable[[], list[str]] | None = None
    consume_user_envelopes: Callable[[], list[dict]] | None = None
    auth_mode: str = "provider"
    native_model: str = ""
    connect_agentpark_mcp: bool = False
    mcp_servers: tuple[str, ...] = ()
    harness_id: str = ""
    acp_config: tuple[str, dict[str, str]] | None = None
    graph_id: str = "default"
    node_instance_id: str = ""
    session_id: str = "default"
    active_group_dispatch_id: str = ""
    approval_mode: str = "interactive"
    input_envelope: dict | None = None
    remote_enabled: bool = False
    remote_worker_id: str = ""
    remote_working_path: str = ""
    group_graph_dir: str = ""
    group_id: str = ""
    access_role: str = "developer"
    config_path: str = ""

    @property
    def provider_label(self) -> str:
        if self.binding is not None:
            return self.binding.provider_id
        return f"{self.harness_id or 'cli'}:native"


def _default_auth_mode(harness_id: str) -> str:
    return "native" if harness_id in {"gemini_cli", "acp_agent"} else "provider"


def resolve_acp_target_installation(context: HarnessContext, *, config_override: dict | None = None) -> str:
    """Resolve the ACP target's installation id without touching session state files."""
    if config_override is not None:
        config = config_override
    else:
        config = read_node_config_optional(context.config_path) if os.path.isfile(context.config_path) else {}
    if not isinstance(config, dict):
        raise ValueError("Harness node config must be a JSON object.")
    values = {**context.values, **config}
    from .acp_targets import DEFAULT_CONFIG, TARGETS, parse_config
    raw_acp_config = values.get("acp_config")
    target, _ = parse_config(raw_acp_config if raw_acp_config is not None else DEFAULT_CONFIG)
    return TARGETS[target].installation


def load_cli_request(harness_id: str, context: HarnessContext, *, config_override: dict | None = None) -> CliRunRequest:
    # CLI/SDK runtimes expose host tools without AgentPark's sandbox contract.
    if context.values.get("access_role") == "nondeveloper":
        raise ValueError(f"{harness_id} does not provide an enforced read-only sandbox; developer access is required.")
    consume_user_inputs = context.values.get("consume_user_inputs")
    if consume_user_inputs is not None and not callable(consume_user_inputs):
        raise TypeError("Harness consume_user_inputs must be callable.")
    consume_user_envelopes = context.values.get("consume_user_envelopes")
    if consume_user_envelopes is not None and not callable(consume_user_envelopes):
        raise TypeError("Harness consume_user_envelopes must be callable.")
    if config_override is not None:
        config = config_override
    else:
        config = read_node_config_optional(context.config_path) if os.path.isfile(context.config_path) else {}
    if not isinstance(config, dict):
        raise ValueError("Harness node config must be a JSON object.")
    values = {**context.values, **config}
    permission_mode = values.get("permission_mode", "auto") if harness_id == "minimax_code" else "auto"
    if permission_mode not in ("default", "auto", "bypassPermissions"):
        raise ValueError("MiniMax Code permission_mode must be default, auto, or bypassPermissions.")
    raw_auth_mode = values.get("auth_mode", _default_auth_mode(harness_id))
    if not isinstance(raw_auth_mode, str) or raw_auth_mode not in {"provider", "native"}:
        raise ValueError("Harness auth_mode must be 'provider' or 'native'.")
    if harness_id == "acp_agent" and raw_auth_mode != "native":
        raise ValueError("ACP Agent uses target-native authentication.")
    if raw_auth_mode == "native" and harness_id not in NATIVE_AUTH_HARNESSES:
        raise ValueError(f"Harness {harness_id!r} does not support native authentication mode.")
    connect_mcp = values.get("connect_agentpark_mcp", False)
    if not isinstance(connect_mcp, bool):
        raise ValueError("Harness connect_agentpark_mcp must be a boolean.")
    mcp_servers: list[str] = []
    if harness_id == "acp_agent":
        from nodes.agent_mcp_loader import MCP_SERVER_NAME_LIST
        from src.mcp.harness_bridge import AGENTPARK_MCP_SERVER_NAME
        raw_mcp_servers = values.get("mcp_servers")
        if raw_mcp_servers is not None:
            mcp_servers = list(MCP_SERVER_NAME_LIST.parse(raw_mcp_servers))
        if connect_mcp and AGENTPARK_MCP_SERVER_NAME not in mcp_servers:
            mcp_servers.insert(0, AGENTPARK_MCP_SERVER_NAME)
        connect_mcp = AGENTPARK_MCP_SERVER_NAME in mcp_servers
    native_model_raw = values.get("native_model", "")
    if not isinstance(native_model_raw, str):
        raise ValueError("Harness native_model must be a string.")
    native_model = native_model_raw.strip()
    remote_enabled = remote_workspace_enabled(values.get("remote_enabled", False))
    if remote_enabled and harness_id != "acp_agent":
        raise ValueError(f"Harness {harness_id} does not support remote device execution; use Agent or ACP Agent instead.")

    binding: ProviderBinding | None = None
    reasoning_effort = ""
    if raw_auth_mode == "provider":
        provider = values.get("provider_id", "")
        model = values.get("model", "")
        if not isinstance(provider, str) or not provider.strip() or not isinstance(model, str):
            raise ValueError("Harness provider_id and model must be strings; provider_id is required.")
        binding = ProviderBinding.resolve(provider.strip(), model.strip())
        if harness_id in {"hermes_agent", "openclaw", "minimax_code", "opencode", "antigravity"}:
            from .reasoning_config import validate_reasoning_effort
            reasoning_effort = validate_reasoning_effort(values.get("reasoning_effort", ""), binding.request_config())

    raw_cwd = values.get("working_path", "")
    instruction = values.get("instruction", "")
    if not isinstance(raw_cwd, str) or not isinstance(instruction, str):
        raise ValueError("Harness working_path and instruction must be strings.")
    remote_worker_id = str(values.get("remote_worker_id") or "").strip() if remote_enabled else ""
    remote_working_path = ""
    node_root = Path(context.config_path).resolve().parent if context.config_path else Path(context.node_directory).resolve()
    harness_dir = Path(context.node_directory).resolve() / ".harness" / harness_id
    workspace_harness_dir = node_root / ".harness" / harness_id
    acp_config = None
    if harness_id == "acp_agent":
        from .acp_targets import DEFAULT_CONFIG, parse_config
        raw_acp_config = values.get("acp_config")
        acp_config = parse_config(raw_acp_config if raw_acp_config is not None else DEFAULT_CONFIG)
        harness_dir /= acp_config[0]
        workspace_harness_dir /= acp_config[0]
    if remote_enabled:
        if not remote_worker_id:
            raise ValueError("ACP remote execution is enabled but no remote device is bound.")
        remote_working_path = raw_cwd.strip()
        if not remote_working_path or not (ntpath.isabs(remote_working_path) or posixpath.isabs(remote_working_path)):
            raise ValueError(f"ACP remote working_path must be an absolute path on the remote device: {remote_working_path}")
        # Run the local ACP CLI inside an empty isolated placeholder directory;
        # all real file/shell work targets the remote device via MCP & host RPC.
        sandbox = workspace_harness_dir / "remote_workspace"
        sandbox.mkdir(parents=True, exist_ok=True)
        cwd = str(sandbox.resolve())
    elif raw_cwd.strip():
        cwd = os.path.abspath(os.path.expanduser(raw_cwd))
        if not os.path.isdir(cwd):
            raise ValueError(f"Harness working_path does not exist: {cwd}")
    else:
        # Native runtimes discover instructions and skills from their workspace.
        # The host application's source tree is never an implicit workspace.
        workspace = workspace_harness_dir / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        cwd = str(workspace)
    previous_binding = (
        [binding.provider_id, binding.model_id, cwd, instruction]
        if binding is not None
        else ["native", native_model, cwd, instruction]
    )
    if remote_enabled:
        previous_binding = [*previous_binding, "remote", remote_worker_id, remote_working_path]
    state_dir = resolve_state_directory(harness_dir, previous_binding=previous_binding)
    graph_id = str(values.get("graph_id") or "default").strip() or "default"
    node_instance_id = str(values.get("node_instance_id") or values.get("node_id") or harness_id).strip()
    session_id = str(context.values.get("session_id") or "default").strip() or "default"
    active_group_dispatch_id = str(context.values.get("active_group_dispatch_id") or "").strip()
    access_role = "developer"
    group_graph_dir = ""
    group_id = ""
    if not context.values.get("group_chat_id"):
        from src.agent_groups.agent_tools import resolve_member_group
        resolved_group = resolve_member_group(node_root, node_instance_id, access_role=access_role)
        if resolved_group is not None:
            group_graph_dir = str(node_root.parent)
            group_id = resolved_group[1].id
            connect_mcp = True
            if harness_id == "acp_agent":
                from src.mcp.harness_bridge import AGENTPARK_MCP_SERVER_NAME
                if AGENTPARK_MCP_SERVER_NAME not in mcp_servers:
                    mcp_servers.insert(0, AGENTPARK_MCP_SERVER_NAME)
    raw_envelope = context.values.get("input_envelope")
    input_envelope = dict(raw_envelope) if isinstance(raw_envelope, dict) else None
    return CliRunRequest(
        binding,
        cwd,
        instruction,
        state_dir,
        context.values.get("cancel_event") or context.values.get("cancel_check"),
        reasoning_effort,
        permission_mode,
        consume_user_inputs,
        consume_user_envelopes=consume_user_envelopes,
        auth_mode=raw_auth_mode,
        native_model=native_model,
        connect_agentpark_mcp=connect_mcp,
        mcp_servers=tuple(mcp_servers),
        harness_id=harness_id,
        graph_id=graph_id,
        acp_config=acp_config,
        approval_mode=values.get('approval_mode', 'interactive') if harness_id == 'acp_agent' else 'interactive',
        node_instance_id=node_instance_id,
        session_id=session_id,
        active_group_dispatch_id=active_group_dispatch_id,
        input_envelope=input_envelope,
        remote_enabled=remote_enabled,
        remote_worker_id=remote_worker_id,
        remote_working_path=remote_working_path,
        group_graph_dir=group_graph_dir,
        group_id=group_id,
        access_role=access_role,
        config_path=context.config_path,
    )
