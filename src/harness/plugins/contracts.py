"""Explicit data contracts and subprocess helpers for Harness CLI plugin managers."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
import re
import subprocess
from typing import Any, Literal, Protocol

from src.workspace_settings import get_workspace_root

PluginAction = Literal["install", "uninstall", "enable", "disable", "update"]

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_OUTPUT_LIMIT = 12000


@dataclass(frozen=True)
class CliPluginItem:
    id: str
    name: str
    version: str = ""
    description: str = ""
    source: str = ""
    installed: bool = True
    enabled: bool = True
    removable: bool = False
    toggleable: bool = False
    updatable: bool = False
    installable: bool = False
    install_spec: str = ""
    supported_platform: bool = True
    platform_note: str = ""
    category: str = ""
    path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CliPluginCapabilities:
    can_install: bool = False
    can_uninstall: bool = False
    can_toggle: bool = False
    can_update: bool = False
    install_placeholder: str = ""
    profiles: tuple[str, ...] = ()
    active_profile: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["profiles"] = list(self.profiles)
        return data


@dataclass(frozen=True)
class CliPluginCatalog:
    harness_id: str
    supported: bool
    capabilities: CliPluginCapabilities
    plugins: list[CliPluginItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_id": self.harness_id,
            "supported": self.supported,
            "capabilities": self.capabilities.to_dict(),
            "plugins": [item.to_dict() for item in self.plugins],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class CliPluginOperationResult:
    harness_id: str
    action: PluginAction
    target: str
    output: str
    restart_required: bool
    catalog: CliPluginCatalog

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_id": self.harness_id,
            "action": self.action,
            "target": self.target,
            "output": self.output[-_OUTPUT_LIMIT:],
            "restart_required": self.restart_required,
            "catalog": self.catalog.to_dict(),
        }


class CliPluginManager(Protocol):
    harness_id: str

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog: ...

    def operate(
        self,
        argv: list[str],
        env: dict[str, str],
        action: PluginAction,
        target: str,
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginOperationResult: ...


def strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text)


def require_nonempty_target(target: str, label: str = "Plugin target") -> str:
    cleaned = target.strip()
    if not cleaned:
        raise ValueError(f"{label} is required.")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"{label} must be a single line.")
    return cleaned


def run_plugin_command(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: str | None = None,
    timeout: float = 120.0,
) -> tuple[str, str]:
    """Execute a CLI plugin subcommand without shell interpolation and raise on failure."""
    completed = subprocess.run(
        argv,
        cwd=cwd or get_workspace_root(),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    if completed.returncode != 0:
        detail = strip_ansi((stderr or stdout).strip())[-_OUTPUT_LIMIT:]
        raise RuntimeError(detail or f"Plugin command failed with exit code {completed.returncode}.")
    return stdout, stderr


def parse_json_output(raw: str, *, context: str) -> Any:
    """Extract a structured JSON document from CLI stdout, rejecting malformed payloads."""
    cleaned = strip_ansi(raw).strip()
    if not cleaned:
        raise ValueError(f"{context} returned empty JSON output.")
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        for start_char, end_char in (("{", "}"), ("[", "]")):
            start = cleaned.find(start_char)
            end = cleaned.rfind(end_char)
            if start != -1 and end > start:
                try:
                    return json.loads(cleaned[start:end + 1])
                except json.JSONDecodeError:
                    continue
        raise ValueError(f"{context} did not return valid JSON output.")
