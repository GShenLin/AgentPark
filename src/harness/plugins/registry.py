"""Registry and lease-coordinated entry points for Harness CLI plugin management."""
from __future__ import annotations

import os
from typing import Any

from src.web_backend.catalog_events import publish_plugins_changed
from ..antigravity_environment import configure_native_environment
from ..install_manager import command_argv, runtime_lease
from ..node_runtime import configure_node_environment
from ..registry import descriptor
from .contracts import CliPluginCapabilities, CliPluginCatalog, CliPluginManager, PluginAction
from .dsh_plugins import DeepSeekHarnessPluginManager
from .marketplace_cli_plugins import (
    ClaudePluginManager,
    CodexPluginManager,
    MiniMaxCodePluginManager,
    WorkBuddyPluginManager,
)
from .runtime_cli_plugins import (
    AntigravityPluginManager,
    HermesPluginManager,
    OpenClawPluginManager,
)
from .text_cli_plugins import (
    GeminiCliPluginManager,
    OpenCodePluginManager,
    PiPackagePluginManager,
    QwenCodePluginManager,
)

_MANAGERS: dict[str, CliPluginManager] = {
    "deepseek_harness": DeepSeekHarnessPluginManager(),
    "claude": ClaudePluginManager(),
    "codex": CodexPluginManager(),
    "minimax_code": MiniMaxCodePluginManager(),
    "openclaw": OpenClawPluginManager(),
    "opencode": OpenCodePluginManager(),
    "antigravity": AntigravityPluginManager(),
    "gemini_cli": GeminiCliPluginManager(),
    "qwen_code": QwenCodePluginManager(),
    "pi": PiPackagePluginManager(),
    "hermes_agent": HermesPluginManager(),
    "workbuddy_cli": WorkBuddyPluginManager(),
}


def supports_plugins(harness_id: str) -> bool:
    descriptor(harness_id)
    return harness_id in _MANAGERS


def _plugin_env(harness_id: str) -> dict[str, str]:
    env = os.environ.copy()
    if descriptor(harness_id).installation == "npm":
        configure_node_environment(env)
    if harness_id == "antigravity":
        configure_native_environment(env)
    elif harness_id == "hermes_agent":
        from ..hermes_pm import environment as hermes_environment
        env.update(hermes_environment())
    return env


def _preserve_installed_path(catalog: dict[str, Any]) -> dict[str, Any]:
    plugins = catalog.get("plugins")
    if not isinstance(plugins, list):
        return catalog
    normalized_plugins: list[Any] = []
    for entry in plugins:
        if not isinstance(entry, dict):
            normalized_plugins.append(entry)
            continue
        item = dict(entry)
        installed_path = (
            item.get("installed_path")
            or item.get("installPath")
            or item.get("path")
            or ""
        )
        if isinstance(installed_path, str) and installed_path.strip():
            cleaned = installed_path.strip()
            item["installed_path"] = cleaned
            if not item.get("path"):
                item["path"] = cleaned
        normalized_plugins.append(item)
    return {**catalog, "plugins": normalized_plugins}


def list_harness_plugins(
    harness_id: str,
    *,
    profile: str = "",
    locale: str = "",
) -> dict[str, Any]:
    descriptor(harness_id)
    manager = _MANAGERS.get(harness_id)
    if manager is None:
        return CliPluginCatalog(
            harness_id=harness_id,
            supported=False,
            capabilities=CliPluginCapabilities(),
        ).to_dict()
    with runtime_lease(harness_id):
        argv = command_argv(harness_id)
        env = _plugin_env(harness_id)
        return _preserve_installed_path(manager.list_plugins(argv, env, profile=profile, locale=locale).to_dict())


def operate_harness_plugin(
    harness_id: str,
    action: PluginAction,
    target: str,
    *,
    profile: str = "",
    locale: str = "",
) -> dict[str, Any]:
    descriptor(harness_id)
    manager = _MANAGERS.get(harness_id)
    if manager is None:
        spec = descriptor(harness_id)
        raise ValueError(f"{spec.name} does not support CLI plugin management.")
    with runtime_lease(harness_id):
        argv = command_argv(harness_id)
        env = _plugin_env(harness_id)
        result = manager.operate(argv, env, action, target, profile=profile, locale=locale).to_dict()
    if isinstance(result.get("catalog"), dict):
        result["catalog"] = _preserve_installed_path(result["catalog"])
    publish_plugins_changed(
        provider_id=harness_id,
        reason=f"plugin_{action}",
        payload={
            "harness_id": harness_id,
            "action": action,
            "target": target,
            "profile": profile,
            "restart_required": bool(result.get("restart_required")),
        },
    )
    return result
