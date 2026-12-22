"""Launch an installed Agent CLI in a standalone interactive terminal window."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from typing import Literal, TypedDict

from src.workspace_settings import get_workspace_root
from .antigravity_environment import configure_native_environment
from .install_manager import command_argv, runtime_lease
from .node_runtime import NodeRuntime, find_node_runtime, format_posix_shell_command
from .registry import AGENTPARK_ACP, KIT_ACP, descriptor

_NON_INTERACTIVE_HARNESSES = frozenset({AGENTPARK_ACP.id, KIT_ACP.id, "codex_acp", "claude_acp"})

_LINUX_TERMINALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("x-terminal-emulator", ("-e",)),
    ("gnome-terminal", ("--",)),
    ("konsole", ("-e",)),
    ("xfce4-terminal", ("-x",)),
    ("alacritty", ("-e",)),
    ("kitty", ()),
    ("xterm", ("-e",)),
)


class TerminalLaunchResult(TypedDict, total=False):
    kind: Literal["terminal", "manual"]
    harness_id: str
    pid: int
    command: str
    cwd: str


def supports_terminal_launch(harness_id: str) -> bool:
    descriptor(harness_id)
    return harness_id not in _NON_INTERACTIVE_HARNESSES


def _validate_dsh_profile(profile: str) -> str:
    cleaned = profile.strip() or "web"
    if cleaned == "desktop":
        raise ValueError("The 'desktop' profile is reserved for DeepSeek Harness Desktop.")
    if any(ch in cleaned for ch in ("/", "\\", "..")) or not all(
        ch.isalnum() or ch in {"-", "_"} for ch in cleaned
    ):
        raise ValueError(f"Invalid DeepSeek Harness profile name: {profile!r}")
    return cleaned


def interactive_launch_spec(
    harness_id: str,
    *,
    profile: str = "",
    node_runtime: NodeRuntime | None = None,
) -> tuple[list[str], dict[str, str]]:
    if not supports_terminal_launch(harness_id):
        spec = descriptor(harness_id)
        raise ValueError(f"{spec.name} is a non-interactive runtime and cannot be launched as a terminal agent.")
    active: NodeRuntime | None = None
    if descriptor(harness_id).installation == "npm":
        active = node_runtime if node_runtime is not None else find_node_runtime()
    argv = list(command_argv(harness_id, runtime=active)) if active is not None else list(command_argv(harness_id))
    env = os.environ.copy()
    if active is not None:
        active.configure_env(env)
    if harness_id == "openclaw":
        argv.append("chat")
    elif harness_id == "deepseek_harness":
        argv.extend(["--profile", _validate_dsh_profile(profile)])
    elif harness_id == "hermes_agent":
        from .hermes_pm import environment as hermes_environment
        env.update(hermes_environment())
        argv.extend(["-m", "hermes_cli.main"])
    elif harness_id == "antigravity":
        configure_native_environment(env)
    elif harness_id == "ark_cli":
        argv.append("+chat")
    return argv, env


def _resolve_cwd(cwd: str) -> str:
    target = Path(cwd).expanduser() if cwd.strip() else Path(get_workspace_root())
    resolved = target.resolve()
    if not resolved.is_dir():
        raise ValueError(f"Terminal working directory does not exist: {resolved}")
    return str(resolved)


def _format_command(argv: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _launch_macos_terminal(argv: list[str], cwd: str, *, node_runtime: NodeRuntime | None = None) -> int | None:
    osascript = shutil.which("osascript")
    if not osascript:
        return None
    shell_cmd = format_posix_shell_command(argv, cwd=cwd, runtime=node_runtime)
    escaped = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
    script = f'tell application "Terminal"\nactivate\ndo script "{escaped}"\nend tell'
    process = subprocess.Popen([osascript, "-e", script], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return process.pid


def _launch_linux_terminal(argv: list[str], cwd: str, env: dict[str, str]) -> int | None:
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        return None
    for binary, prefix in _LINUX_TERMINALS:
        executable = shutil.which(binary)
        if not executable:
            continue
        process = subprocess.Popen(
            [executable, *prefix, *argv],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return process.pid
    return None


def launch_harness_terminal(
    harness_id: str,
    *,
    cwd: str = "",
    profile: str = "",
) -> TerminalLaunchResult:
    """Open a dedicated terminal running the selected Harness CLI interactively."""
    if not supports_terminal_launch(harness_id):
        spec = descriptor(harness_id)
        raise ValueError(f"{spec.name} does not support launching an interactive terminal.")
    target_cwd = _resolve_cwd(cwd)
    with runtime_lease(harness_id):
        node_rt = find_node_runtime() if descriptor(harness_id).installation == "npm" else None
        argv, env = interactive_launch_spec(harness_id, profile=profile, node_runtime=node_rt)
        command_text = _format_command(argv)
        if os.name == "nt":
            process = subprocess.Popen(
                argv,
                cwd=target_cwd,
                env=env,
                creationflags=subprocess.CREATE_NEW_CONSOLE,
            )
            return {
                "kind": "terminal",
                "harness_id": harness_id,
                "pid": process.pid,
                "command": command_text,
                "cwd": target_cwd,
            }
        if sys.platform == "darwin":
            pid = _launch_macos_terminal(argv, target_cwd, node_runtime=node_rt)
            if pid is not None:
                return {
                    "kind": "terminal",
                    "harness_id": harness_id,
                    "pid": pid,
                    "command": command_text,
                    "cwd": target_cwd,
                }
        else:
            pid = _launch_linux_terminal(argv, target_cwd, env)
            if pid is not None:
                return {
                    "kind": "terminal",
                    "harness_id": harness_id,
                    "pid": pid,
                    "command": command_text,
                    "cwd": target_cwd,
                }
        return {
            "kind": "manual",
            "harness_id": harness_id,
            "command": format_posix_shell_command(argv, cwd=target_cwd, runtime=node_rt),
            "cwd": target_cwd,
        }
