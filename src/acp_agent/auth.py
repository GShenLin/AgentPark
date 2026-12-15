"""ACP v1 terminal authentication descriptor and interactive provider setup."""
from __future__ import annotations

from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import sys
from typing import Callable, TextIO

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.local_model_bindings import project_creation_fields, save_creation_fields
from src.provider_api_key_store import (
    ApiKeyAliasValidationError,
    api_key_store_path,
    load_api_key_store,
)
from src.workspace_settings import get_workspace_root, load_or_create_workspace_settings

from .rpc import RpcError

AUTH_REQUIRED_CODE = -32000
TERMINAL_AUTH_METHOD_ID = "agentpark-setup"
STANDALONE_BINARY_STEM = "agentpark-acp"


@dataclass(frozen=True)
class ProviderPreset:
    key: str
    label: str
    provider_type: str
    base_url: str
    default_model: str
    responses_api: bool = False


PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset("openai", "OpenAI", "openai", "https://api.openai.com/v1", "gpt-5.4", responses_api=True),
    ProviderPreset("claude", "Anthropic Claude", "claude", "https://api.anthropic.com/v1", "claude-sonnet-4-6"),
    ProviderPreset(
        "gemini",
        "Google Gemini",
        "gemini",
        "https://generativelanguage.googleapis.com/v1beta",
        "gemini-2.5-pro",
    ),
    ProviderPreset("deepseek", "DeepSeek", "deepseek", "https://api.deepseek.com/v1", "deepseek-chat"),
    ProviderPreset("kimi", "Moonshot Kimi", "kimi", "https://api.moonshot.cn/v1", "kimi-k2.5"),
    ProviderPreset("grok", "xAI Grok", "grok", "https://api.x.ai/v1", "grok-4"),
    ProviderPreset(
        "doubao",
        "Volcengine Ark (Doubao)",
        "doubao",
        "https://ark.cn-beijing.volces.com/api/v3",
        "doubao-seed-1-6-250615",
    ),
    ProviderPreset("zhipu", "Zhipu GLM", "zhipu", "https://open.bigmodel.cn/api/paas/v4", "glm-4.5"),
    ProviderPreset("custom", "Custom OpenAI-compatible", "openai", "", ""),
)


def is_standalone_acp_binary() -> bool:
    if not getattr(sys, "frozen", False):
        return False
    return Path(sys.executable).stem.lower() == STANDALONE_BINARY_STEM


def resolve_acp_workspace_root(explicit_root: str | None = None) -> Path:
    if explicit_root:
        root = Path(explicit_root).resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(str(root))
        return root
    configured = str(os.environ.get("AGENTPARK_WORKSPACE_ROOT") or "").strip()
    if configured:
        return Path(configured).resolve()
    if is_standalone_acp_binary():
        sibling_config = Path(sys.executable).resolve().parent / "config" / "modelProvider.json"
        if not sibling_config.is_file():
            return (Path.home() / ".agentpark").resolve()
    return Path(get_workspace_root()).resolve()


def _terminal_auth_invocation() -> tuple[str, list[str]]:
    if getattr(sys, "frozen", False):
        if is_standalone_acp_binary():
            return sys.executable, ["--setup"]
        return sys.executable, ["acp", "--setup"]
    return sys.executable, ["-m", "src.cli", "acp", "--setup"]


def terminal_auth_method() -> dict:
    command, args = _terminal_auth_invocation()
    return {
        "id": TERMINAL_AUTH_METHOD_ID,
        "name": "Configure Model Provider",
        "description": "Configure an LLM provider and API key in the terminal for AgentPark",
        "type": "terminal",
        "args": ["--setup"],
        "_meta": {
            "terminal-auth": {
                "command": command,
                "args": args,
                "label": "Configure Model Provider",
            }
        },
    }


def auth_required_error(detail: str = "") -> RpcError:
    message = "Authentication required. Run AgentPark setup ('--setup') to configure a model provider."
    if detail:
        message = f"{message} ({detail})"
    return RpcError(AUTH_REQUIRED_CODE, message, {"authMethods": [terminal_auth_method()]})


def upsert_api_key_alias(store_path: Path, *, name: str, api_key: str) -> None:
    safe_name = str(name or "").strip()
    safe_api_key = str(api_key or "").strip()
    if not safe_name or safe_name != str(name):
        raise ApiKeyAliasValidationError("API key alias must be a non-empty string without surrounding whitespace.")
    if not safe_api_key:
        raise ApiKeyAliasValidationError("API key is required.")
    resolved = str(store_path.resolve())

    def persist() -> None:
        payload = load_api_key_store(resolved) if os.path.isfile(resolved) else {}
        payload[safe_name] = safe_api_key
        atomic_write_text(
            resolved,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if os.name != "nt":
            try:
                os.chmod(resolved, 0o600)
            except OSError:
                pass

    run_with_interprocess_lock(resolved + ".lock", persist)


def save_provider_entry(
    workspace_root: Path,
    *,
    provider_id: str,
    provider_type: str,
    base_url: str,
    model: str,
    api_key: str,
    responses_api: bool = False,
) -> Path:
    pid = provider_id.strip()
    if not pid or pid != provider_id:
        raise ValueError("Provider ID must be non-empty without surrounding whitespace.")
    model_id = model.strip()
    if not model_id:
        raise ValueError("Model ID is required.")
    url = base_url.strip().rstrip("/")
    if not url:
        raise ValueError("Base URL is required.")

    workspace_root.mkdir(parents=True, exist_ok=True)
    alias_name = f"acp-{pid}"
    upsert_api_key_alias(Path(api_key_store_path(str(workspace_root))), name=alias_name, api_key=api_key)

    config_path = Path(
        os.environ.get("AGENTPARK_CONFIG_PATH", "").strip()
        or str(workspace_root / "config" / "modelProvider.json")
    ).resolve()
    config_path.parent.mkdir(parents=True, exist_ok=True)

    entry: dict = {
        "type": provider_type,
        "authMode": "api_key",
        "apiKey": alias_name,
        "baseUrl": url,
        "models": [model_id],
        "supportmode": ["chat"],
        "streamEnabled": True,
    }
    if responses_api:
        entry["responsesApi"] = True
        entry["responsesReplayReasoningItems"] = True

    def persist_config() -> None:
        if config_path.is_file():
            data = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object in {config_path}")
        else:
            data = {}
        providers = data.get("providers")
        if not isinstance(providers, dict):
            providers = {}
            data["providers"] = providers
        providers[pid] = entry
        atomic_write_text(
            str(config_path),
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    run_with_interprocess_lock(str(config_path) + ".lock", persist_config)
    load_or_create_workspace_settings(str(workspace_root / "config" / "config.json"))
    defaults = project_creation_fields()
    defaults["provider_id"] = pid
    defaults["model"] = model_id
    save_creation_fields(defaults)
    return config_path


def _prompt(
    label: str,
    *,
    default: str = "",
    input_fn: Callable[[str], str],
    required: bool = True,
) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        raw = input_fn(f"{label}{suffix}: ").strip()
        value = raw or default
        if value or not required:
            return value


def _select_preset(input_fn: Callable[[str], str], out: TextIO) -> ProviderPreset:
    out.write("Select a model provider:\n")
    for idx, preset in enumerate(PROVIDER_PRESETS, start=1):
        out.write(f"  {idx}. {preset.label} ({preset.key})\n")
    out.flush()
    by_key = {preset.key: preset for preset in PROVIDER_PRESETS}
    while True:
        choice = input_fn("Provider [1]: ").strip().lower() or "1"
        if choice in by_key:
            return by_key[choice]
        if choice.isdigit():
            index = int(choice) - 1
            if 0 <= index < len(PROVIDER_PRESETS):
                return PROVIDER_PRESETS[index]
        out.write("Invalid selection. Enter a number or provider key.\n")
        out.flush()


def run_terminal_setup(
    workspace_root: Path | None = None,
    *,
    input_fn: Callable[[str], str] = input,
    secret_fn: Callable[[str], str] | None = None,
    output: TextIO | None = None,
) -> int:
    out = output or sys.stdout
    root = (workspace_root or resolve_acp_workspace_root()).resolve()
    os.environ["AGENTPARK_WORKSPACE_ROOT"] = str(root)
    if not os.environ.get("AGENTPARK_CONFIG_PATH", "").strip():
        os.environ["AGENTPARK_CONFIG_PATH"] = str(root / "config" / "modelProvider.json")

    out.write(f"AgentPark ACP Setup\nConfiguration directory: {root}\n\n")
    out.flush()
    read_secret = secret_fn or (getpass.getpass if sys.stdin.isatty() else input_fn)
    try:
        preset = _select_preset(input_fn, out)
        default_pid = preset.key if preset.key != "custom" else "custom-openai"
        provider_id = _prompt("Provider ID", default=default_pid, input_fn=input_fn)
        base_url = _prompt("Base URL", default=preset.base_url, input_fn=input_fn)
        model_id = _prompt("Model ID", default=preset.default_model, input_fn=input_fn)
        api_key = ""
        while not api_key:
            api_key = read_secret("API Key: ").strip()
            if not api_key:
                out.write("API key cannot be empty.\n")
                out.flush()

        config_path = save_provider_entry(
            root,
            provider_id=provider_id,
            provider_type=preset.provider_type,
            base_url=base_url,
            model=model_id,
            api_key=api_key,
            responses_api=preset.responses_api,
        )
    except (EOFError, KeyboardInterrupt):
        out.write("\nSetup cancelled.\n")
        out.flush()
        return 1
    except Exception as exc:
        out.write(f"\nSetup failed: {exc}\n")
        out.flush()
        return 1

    out.write(f"\nSaved provider '{provider_id}' ({model_id}) to {config_path}\n")
    out.write("AgentPark ACP is ready.\n")
    out.flush()
    return 0
