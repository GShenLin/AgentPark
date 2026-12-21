"""JSON plugin managers for marketplace-based Agent CLIs (Claude, WorkBuddy, MiniMax, Codex)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import subprocess
from typing import Any

from .contracts import (
    CliPluginCapabilities,
    CliPluginCatalog,
    CliPluginItem,
    CliPluginOperationResult,
    PluginAction,
    parse_json_output,
    require_nonempty_target,
    run_plugin_command,
    strip_ansi,
)


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _sort_plugins(items: list[CliPluginItem]) -> list[CliPluginItem]:
    return sorted(
        items,
        key=lambda item: (
            0 if (item.installed and item.enabled) else (1 if item.installed else 2),
            item.name.lower(),
        ),
    )


def _run_action(
    argv: list[str],
    env: dict[str, str],
    cmd_args: list[str],
    *,
    timeout: float = 240.0,
) -> str:
    stdout, stderr = run_plugin_command([*argv, *cmd_args], env=env, timeout=timeout)
    return strip_ansi((stdout + "\n" + stderr).strip())


class _ClaudeLikePluginManager:
    """Shared JSON protocol for Claude Code and WorkBuddy (CodeBuddy) Code CLI."""

    def __init__(self, harness_id: str, *, supports_available_flag: bool) -> None:
        self.harness_id = harness_id
        self._supports_available_flag = supports_available_flag

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        cmd = [*argv, "plugin", "list", "--available", "--json"] if self._supports_available_flag else [*argv, "plugin", "list", "--json"]
        stdout, _ = run_plugin_command(cmd, env=env, timeout=30.0)
        payload = parse_json_output(stdout, context=f"{self.harness_id} plugin list")
        installed_raw = payload.get("installed", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        available_raw = payload.get("available", []) if isinstance(payload, dict) else []

        items: list[CliPluginItem] = []
        seen_ids: set[str] = set()
        for entry in installed_raw:
            if not isinstance(entry, dict):
                continue
            plugin_id = _str(entry.get("id") or entry.get("pluginId") or entry.get("name"))
            if not plugin_id or plugin_id in seen_ids:
                continue
            seen_ids.add(plugin_id)
            is_builtin = plugin_id.endswith("@builtin")
            source = "builtin" if is_builtin else (_str(entry.get("marketplaceName")) or _str(entry.get("scope")) or "installed")
            items.append(CliPluginItem(
                id=plugin_id,
                name=_str(entry.get("displayName")) or _str(entry.get("name")) or plugin_id,
                version="" if _str(entry.get("version")) == "unknown" else _str(entry.get("version")),
                description=_str(entry.get("summary")) or _str(entry.get("description")),
                source=source,
                installed=True,
                enabled=bool(entry.get("enabled", True)),
                removable=not is_builtin,
                toggleable=True,
                updatable=not is_builtin,
                category=_str(entry.get("category")),
                path=_str(entry.get("installPath")),
            ))
        for entry in available_raw:
            if not isinstance(entry, dict):
                continue
            plugin_id = _str(entry.get("pluginId") or entry.get("id") or entry.get("name"))
            marketplace = _str(entry.get("marketplaceName"))
            if plugin_id and marketplace and "@" not in plugin_id:
                plugin_id = f"{plugin_id}@{marketplace}"
            if not plugin_id or plugin_id in seen_ids:
                continue
            seen_ids.add(plugin_id)
            items.append(CliPluginItem(
                id=plugin_id,
                name=_str(entry.get("displayName")) or _str(entry.get("name")) or plugin_id,
                version=_str(entry.get("version")),
                description=_str(entry.get("summary")) or _str(entry.get("description")),
                source=marketplace or "marketplace",
                installed=False,
                enabled=False,
                removable=False,
                toggleable=False,
                updatable=False,
                installable=True,
                install_spec=plugin_id,
                category=_str(entry.get("category")),
            ))
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=True,
                can_update=True,
                install_placeholder="plugin@marketplace",
            ),
            plugins=_sort_plugins(items),
        )

    def operate(
        self,
        argv: list[str],
        env: dict[str, str],
        action: PluginAction,
        target: str,
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginOperationResult:
        cleaned = require_nonempty_target(target)
        verb_map = {
            "install": ["plugin", "install", cleaned],
            "uninstall": ["plugin", "uninstall", cleaned],
            "enable": ["plugin", "enable", cleaned],
            "disable": ["plugin", "disable", cleaned],
            "update": ["plugin", "update", cleaned],
        }
        output = _run_action(argv, env, verb_map[action])
        catalog = self.list_plugins(argv, env, profile=profile, locale=locale)
        return CliPluginOperationResult(
            harness_id=self.harness_id,
            action=action,
            target=cleaned,
            output=output,
            restart_required=True,
            catalog=catalog,
        )


class MiniMaxCodePluginManager:
    harness_id = "minimax_code"

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        stdout, _ = run_plugin_command([*argv, "plugin", "list", "--available", "--json"], env=env, timeout=30.0)
        payload = parse_json_output(stdout, context="mcode plugin list")
        if not isinstance(payload, dict):
            raise ValueError("mcode plugin list did not return a JSON object.")
        items: list[CliPluginItem] = []
        seen: set[str] = set()
        for bucket, default_installed in (("installed", True), ("available", False)):
            entries = payload.get(bucket, [])
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                plugin_id = _str(entry.get("pluginId") or entry.get("name"))
                if not plugin_id or plugin_id in seen:
                    continue
                seen.add(plugin_id)
                installed = bool(entry.get("installed", default_installed))
                items.append(CliPluginItem(
                    id=plugin_id,
                    name=_str(entry.get("displayName")) or _str(entry.get("name")) or plugin_id,
                    version=_str(entry.get("version")),
                    description=_str(entry.get("description")),
                    source=_str(entry.get("marketplaceName")) or "official",
                    installed=installed,
                    enabled=bool(entry.get("enabled", False)) if installed else False,
                    removable=installed,
                    toggleable=installed,
                    updatable=False,
                    installable=not installed,
                    install_spec=plugin_id,
                ))
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=True,
                can_update=False,
                install_placeholder="plugin@marketplace",
            ),
            plugins=_sort_plugins(items),
        )

    def operate(
        self,
        argv: list[str],
        env: dict[str, str],
        action: PluginAction,
        target: str,
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginOperationResult:
        cleaned = require_nonempty_target(target)
        verb_map = {
            "install": ["plugin", "add", cleaned],
            "uninstall": ["plugin", "remove", cleaned],
            "enable": ["plugin", "enable", cleaned],
            "disable": ["plugin", "disable", cleaned],
        }
        if action not in verb_map:
            raise ValueError(f"MiniMax Code CLI does not support plugin action: {action}")
        output = _run_action(argv, env, verb_map[action])
        catalog = self.list_plugins(argv, env, profile=profile, locale=locale)
        return CliPluginOperationResult(
            harness_id=self.harness_id,
            action=action,
            target=cleaned,
            output=output,
            restart_required=True,
            catalog=catalog,
        )


class CodexPluginManager:
    harness_id = "codex"

    def _marketplaces(self, argv: list[str], env: dict[str, str]) -> list[str]:
        stdout, _ = run_plugin_command([*argv, "plugin", "marketplace", "list"], env=env, timeout=15.0)
        names: list[str] = []
        for raw_line in strip_ansi(stdout).splitlines():
            line = raw_line.strip()
            if not line or line.upper().startswith("MARKETPLACE"):
                continue
            token = line.split()[0]
            if token and token not in names:
                names.append(token)
        return names

    def _query_marketplace(self, argv: list[str], env: dict[str, str], marketplace: str) -> tuple[list[CliPluginItem], str]:
        try:
            stdout, _ = run_plugin_command(
                [*argv, "plugin", "list", "--marketplace", marketplace, "--available", "--json"],
                env=env,
                timeout=12.0,
            )
            payload = parse_json_output(stdout, context=f"codex plugin list ({marketplace})")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            return [], f"Codex marketplace '{marketplace}' could not be queried: {exc}"
        if not isinstance(payload, dict):
            return [], f"Codex marketplace '{marketplace}' returned unexpected output."
        items: list[CliPluginItem] = []
        seen: set[str] = set()
        for bucket, default_installed in (("installed", True), ("available", False)):
            entries = payload.get(bucket, [])
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                plugin_id = _str(entry.get("pluginId") or entry.get("name"))
                if not plugin_id or plugin_id in seen:
                    continue
                seen.add(plugin_id)
                installed = bool(entry.get("installed", default_installed))
                src_block = entry.get("source") if isinstance(entry.get("source"), dict) else {}
                items.append(CliPluginItem(
                    id=plugin_id,
                    name=_str(entry.get("displayName")) or _str(entry.get("name")) or plugin_id,
                    version=_str(entry.get("version")),
                    description=_str(entry.get("description")),
                    source=_str(entry.get("marketplaceName")) or marketplace,
                    installed=installed,
                    enabled=bool(entry.get("enabled", installed)) if installed else False,
                    removable=installed,
                    toggleable=False,
                    updatable=False,
                    installable=not installed,
                    install_spec=plugin_id,
                    path=_str(src_block.get("path")),
                ))
        return items, ""

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        marketplaces = self._marketplaces(argv, env)
        items: list[CliPluginItem] = []
        warnings: list[str] = []
        seen: set[str] = set()
        if marketplaces:
            with ThreadPoolExecutor(max_workers=min(4, len(marketplaces))) as pool:
                results = list(pool.map(lambda mp: self._query_marketplace(argv, env, mp), marketplaces))
            for mp_items, warning in results:
                if warning:
                    warnings.append(warning)
                for item in mp_items:
                    if item.id not in seen:
                        seen.add(item.id)
                        items.append(item)
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=False,
                can_update=False,
                install_placeholder="plugin@marketplace",
            ),
            plugins=_sort_plugins(items),
            warnings=warnings,
        )

    def operate(
        self,
        argv: list[str],
        env: dict[str, str],
        action: PluginAction,
        target: str,
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginOperationResult:
        cleaned = require_nonempty_target(target)
        verb_map = {"install": ["plugin", "add", cleaned], "uninstall": ["plugin", "remove", cleaned]}
        if action not in verb_map:
            raise ValueError(f"Codex CLI does not support plugin action: {action}")
        output = _run_action(argv, env, verb_map[action])
        catalog = self.list_plugins(argv, env, profile=profile, locale=locale)
        return CliPluginOperationResult(
            harness_id=self.harness_id,
            action=action,
            target=cleaned,
            output=output,
            restart_required=True,
            catalog=catalog,
        )


def ClaudePluginManager() -> _ClaudeLikePluginManager:
    return _ClaudeLikePluginManager("claude", supports_available_flag=True)


def WorkBuddyPluginManager() -> _ClaudeLikePluginManager:
    return _ClaudeLikePluginManager("workbuddy_cli", supports_available_flag=False)
