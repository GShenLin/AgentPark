"""Resolve the Claude Code CLI executable on Windows and POSIX without requiring claude_agent_sdk."""
from __future__ import annotations

import os
from pathlib import Path
import shutil

from src.harness.installation import external_npm_installation


def resolve_claude_cli_path(command: str, *, windows: bool | None = None) -> str:
    value = str(command or "").strip()
    resolved = shutil.which(value or "claude")
    if not resolved:
        raise FileNotFoundError(f"Claude executable was not found: {value or 'claude'}")
    path = os.path.abspath(resolved)
    is_windows = (os.name == "nt") if windows is None else windows
    if not is_windows:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Claude executable does not exist: {path}")
        return path
    if path.casefold().endswith((".cmd", ".bat", ".ps1")):
        installation = external_npm_installation("claude", path, windows=True)
        package_root = (installation.package_base / "node_modules" / installation.package).resolve()
        executable = (package_root / "bin" / "claude.exe").resolve()
        if not executable.is_relative_to(package_root) or not executable.is_file():
            raise ValueError(
                "Claude Agent SDK on Windows requires the native claude.exe inside the verified "
                f"@anthropic-ai/claude-code package; missing {package_root / 'bin' / 'claude.exe'}."
            )
        path = str(executable)
    if not path.casefold().endswith(".exe") or not os.path.isfile(path):
        raise ValueError(
            "Claude Agent SDK on Windows requires the native claude.exe; "
            f"resolved {value or 'claude'!r} to {path!r}."
        )
    return path
