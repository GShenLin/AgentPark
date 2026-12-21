"""Single source of truth for the Windows Tauri desktop host binary."""
from __future__ import annotations

import os
from pathlib import Path

DESKTOP_HOST_RELATIVE_PATH = Path("desktop") / "tauri-host" / "bin" / "AgentParkDesktop.exe"
DESKTOP_HOST_SETUP_HINT = (
    "powershell -NoProfile -ExecutionPolicy Bypass -File "
    "scripts/ensure_node_window_runtime.ps1 -WorkspaceRoot ."
)


def desktop_host_executable(root: Path) -> Path:
    return root / DESKTOP_HOST_RELATIVE_PATH


def desktop_host_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["AGENTPARK_WORKSPACE_ROOT"] = str(root.resolve())
    return env
