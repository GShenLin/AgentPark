"""CLI plugin/extension managers for Harnesses whose list commands emit plain text."""
from __future__ import annotations

import re

from .contracts import (
    CliPluginCapabilities,
    CliPluginCatalog,
    CliPluginItem,
    CliPluginOperationResult,
    PluginAction,
    require_nonempty_target,
    run_plugin_command,
    strip_ansi,
)

_EXT_HEADER_RE = re.compile(r"^(?P<mark>[✓✔✗✘×●○•-])?\s*(?P<name>[^\s(]+)(?:\s+\((?P<version>[^)]+)\))?(?:\s+-\s+(?P<state>enabled|disabled))?$", re.IGNORECASE)


def _run_text_action(argv: list[str], env: dict[str, str], cmd_args: list[str], *, timeout: float = 240.0) -> str:
    stdout, stderr = run_plugin_command([*argv, *cmd_args], env=env, timeout=timeout)
    return strip_ansi((stdout + "\n" + stderr).strip())


class OpenCodePluginManager:
    harness_id = "opencode"

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        stdout, _ = run_plugin_command([*argv, "plugin", "list"], env=env, timeout=25.0)
        text = strip_ansi(stdout).strip()
        items: list[CliPluginItem] = []
        if text and "no plugins found" not in text.lower():
            for raw_line in text.splitlines():
                line = raw_line.strip().lstrip("•-*").strip()
                if not line or line.lower().startswith("plugins") or set(line) <= {"-", "="}:
                    continue
                tokens = line.split()
                plugin_id = tokens[0]
                version = tokens[1] if len(tokens) > 1 and tokens[1].startswith(("v", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9")) else ""
                items.append(CliPluginItem(
                    id=plugin_id,
                    name=plugin_id,
                    version=version,
                    source="global",
                    installed=True,
                    enabled=True,
                    removable=True,
                    toggleable=False,
                    updatable=True,
                ))
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=False,
                can_update=True,
                install_placeholder="npm package or git URL",
            ),
            plugins=items,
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
            "update": ["plugin", "update"],
        }
        if action not in verb_map:
            raise ValueError(f"OpenCode CLI does not support plugin action: {action}")
        output = _run_text_action(argv, env, verb_map[action])
        catalog = self.list_plugins(argv, env, profile=profile, locale=locale)
        return CliPluginOperationResult(
            harness_id=self.harness_id,
            action=action,
            target=cleaned,
            output=output,
            restart_required=True,
            catalog=catalog,
        )


class PiPackagePluginManager:
    harness_id = "pi"

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        stdout, _ = run_plugin_command([*argv, "list"], env=env, timeout=25.0)
        text = strip_ansi(stdout)
        items: list[CliPluginItem] = []
        if "no packages installed" not in text.lower():
            current_scope = "user"
            for raw_line in text.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                lower = stripped.lower()
                if lower.startswith("user packages"):
                    current_scope = "user"
                    continue
                if lower.startswith("project packages"):
                    current_scope = "project"
                    continue
                indent = len(raw_line) - len(raw_line.lstrip(" "))
                if indent >= 4 and items:
                    prev = items[-1]
                    items[-1] = CliPluginItem(**{**prev.to_dict(), "path": stripped})
                else:
                    pkg_source = stripped.removesuffix(" (filtered)").strip()
                    items.append(CliPluginItem(
                        id=pkg_source,
                        name=pkg_source,
                        source=current_scope,
                        installed=True,
                        enabled=True,
                        removable=True,
                        toggleable=False,
                        updatable=True,
                    ))
        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=False,
                can_update=True,
                install_placeholder="npm:pkg, git:url, or local path",
            ),
            plugins=items,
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
            "install": ["install", cleaned],
            "uninstall": ["remove", cleaned],
            "update": ["update", cleaned],
        }
        if action not in verb_map:
            raise ValueError(f"Pi CLI does not support plugin action: {action}")
        output = _run_text_action(argv, env, verb_map[action])
        catalog = self.list_plugins(argv, env, profile=profile, locale=locale)
        return CliPluginOperationResult(
            harness_id=self.harness_id,
            action=action,
            target=cleaned,
            output=output,
            restart_required=True,
            catalog=catalog,
        )


class _GeminiStyleExtensionsManager:
    """Shared extension CLI protocol for Qwen Code and Gemini CLI."""

    def __init__(self, harness_id: str) -> None:
        self.harness_id = harness_id

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        stdout, _ = run_plugin_command([*argv, "extensions", "list"], env=env, timeout=25.0)
        text = strip_ansi(stdout)
        items: list[CliPluginItem] = []
        if text.strip() and "no extensions installed" not in text.lower():
            current: dict[str, object] | None = None

            def flush() -> None:
                if not current:
                    return
                name = str(current["name"])
                items.append(CliPluginItem(
                    id=name,
                    name=name,
                    version=str(current.get("version") or ""),
                    description=str(current.get("description") or ""),
                    source=str(current.get("source") or "user"),
                    installed=True,
                    enabled=bool(current.get("enabled", True)),
                    removable=True,
                    toggleable=True,
                    updatable=True,
                    path=str(current.get("path") or ""),
                ))

            for raw_line in text.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                indent = len(raw_line) - len(raw_line.lstrip(" "))
                if indent >= 2 and current is not None:
                    lower = stripped.lower()
                    if lower.startswith("path:"):
                        current["path"] = stripped.split(":", 1)[1].strip()
                    elif lower.startswith("source:"):
                        current["source"] = stripped.split(":", 1)[1].strip()
                    elif lower.startswith("enabled"):
                        val = stripped.split(":", 1)[-1].strip().lower()
                        current["enabled"] = val not in {"false", "no", "disabled"}
                    continue
                match = _EXT_HEADER_RE.match(stripped)
                if match:
                    flush()
                    mark = match.group("mark") or ""
                    state = (match.group("state") or "").lower()
                    enabled = (mark not in {"✗", "✘", "×", "○"}) and (state != "disabled")
                    current = {
                        "name": match.group("name"),
                        "version": (match.group("version") or "").strip(),
                        "enabled": enabled,
                        "source": "user",
                        "path": "",
                    }
            flush()

        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=True,
                can_update=True,
                install_placeholder="git URL, npm package, or local path",
            ),
            plugins=items,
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
            "install": ["extensions", "install", cleaned],
            "uninstall": ["extensions", "uninstall", cleaned],
            "enable": ["extensions", "enable", cleaned],
            "disable": ["extensions", "disable", cleaned],
            "update": ["extensions", "update", cleaned],
        }
        output = _run_text_action(argv, env, verb_map[action])
        catalog = self.list_plugins(argv, env, profile=profile, locale=locale)
        return CliPluginOperationResult(
            harness_id=self.harness_id,
            action=action,
            target=cleaned,
            output=output,
            restart_required=True,
            catalog=catalog,
        )


QwenCodePluginManager = lambda: _GeminiStyleExtensionsManager("qwen_code")
GeminiCliPluginManager = lambda: _GeminiStyleExtensionsManager("gemini_cli")
