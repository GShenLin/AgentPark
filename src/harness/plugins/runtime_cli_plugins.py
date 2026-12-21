"""JSON plugin managers for runtime-bundled Agent CLIs (OpenClaw, Antigravity, Hermes)."""
from __future__ import annotations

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


def _run_action(argv: list[str], env: dict[str, str], cmd_args: list[str], *, timeout: float = 240.0) -> str:
    stdout, stderr = run_plugin_command([*argv, *cmd_args], env=env, timeout=timeout)
    return strip_ansi((stdout + "\n" + stderr).strip())


class OpenClawPluginManager:
    harness_id = "openclaw"

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        stdout, _ = run_plugin_command([*argv, "plugins", "list", "--json"], env=env, timeout=30.0)
        payload = parse_json_output(stdout, context="openclaw plugins list")
        raw_plugins = payload.get("plugins", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        items: list[CliPluginItem] = []
        for entry in raw_plugins:
            if not isinstance(entry, dict):
                continue
            plugin_id = _str(entry.get("id") or entry.get("name"))
            if not plugin_id:
                continue
            origin = _str(entry.get("origin")) or "installed"
            is_bundled = origin == "bundled"
            items.append(CliPluginItem(
                id=plugin_id,
                name=_str(entry.get("name")) or plugin_id,
                version=_str(entry.get("version")),
                description=_str(entry.get("description")),
                source=origin,
                installed=True,
                enabled=bool(entry.get("enabled", False)),
                removable=not is_bundled,
                toggleable=True,
                updatable=not is_bundled,
                path=_str(entry.get("rootDir") or entry.get("source")),
            ))
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=True,
                can_update=True,
                install_placeholder="package or npm:pkg or git URL",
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
            "install": ["plugins", "install", cleaned],
            "uninstall": ["plugins", "uninstall", cleaned],
            "enable": ["plugins", "enable", cleaned],
            "disable": ["plugins", "disable", cleaned],
            "update": ["plugins", "update", cleaned],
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


class AntigravityPluginManager:
    harness_id = "antigravity"

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        stdout, _ = run_plugin_command([*argv, "plugin", "list", "--json"], env=env, timeout=25.0)
        payload = parse_json_output(stdout, context="agy plugin list")
        raw_plugins = payload if isinstance(payload, list) else (payload.get("plugins", []) if isinstance(payload, dict) else [])
        items: list[CliPluginItem] = []
        for entry in raw_plugins:
            if not isinstance(entry, dict):
                continue
            name = _str(entry.get("name") or entry.get("id"))
            if not name:
                continue
            items.append(CliPluginItem(
                id=name,
                name=name,
                version=_str(entry.get("version")),
                description=_str(entry.get("description")),
                source=_str(entry.get("source")) or "installed",
                installed=True,
                enabled=bool(entry.get("enabled", True)),
                removable=True,
                toggleable=True,
                updatable=False,
                path=_str(entry.get("path")),
            ))
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=True,
                can_update=False,
                install_placeholder="plugin[@marketplace] or local path",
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
        }
        if action not in verb_map:
            raise ValueError(f"Antigravity CLI does not support plugin action: {action}")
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


class HermesPluginManager:
    harness_id = "hermes_agent"

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        stdout, _ = run_plugin_command([*argv, "-m", "hermes_cli.main", "plugins", "list", "--json"], env=env, timeout=30.0)
        payload = parse_json_output(stdout, context="hermes plugins list")
        if not isinstance(payload, list):
            raise ValueError("hermes plugins list did not return a JSON array.")
        items: list[CliPluginItem] = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            name = _str(entry.get("name"))
            if not name:
                continue
            source = _str(entry.get("source")) or "installed"
            is_bundled = source == "bundled"
            status = _str(entry.get("status")).lower()
            items.append(CliPluginItem(
                id=name,
                name=name,
                version=_str(entry.get("version")),
                description=_str(entry.get("description")),
                source=source,
                installed=True,
                enabled=(status == "enabled"),
                removable=not is_bundled,
                toggleable=True,
                updatable=not is_bundled,
            ))
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=True,
                can_update=True,
                install_placeholder="plugin name, owner/repo, or git URL",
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
            "install": ["-m", "hermes_cli.main", "plugins", "install", cleaned],
            "uninstall": ["-m", "hermes_cli.main", "plugins", "remove", cleaned],
            "enable": ["-m", "hermes_cli.main", "plugins", "enable", cleaned],
            "disable": ["-m", "hermes_cli.main", "plugins", "disable", cleaned],
            "update": ["-m", "hermes_cli.main", "plugins", "update", cleaned],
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
