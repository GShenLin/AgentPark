"""Launch the native agent without a web server, console window or HTTP listener."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from .auth import is_standalone_acp_binary, resolve_acp_workspace_root, run_terminal_setup


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--graph", default="default", help="Project scope for AgentPark ACP session history.")
    parser.add_argument("--workspace-root", help="AgentPark installation and settings directory.")
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Run interactive terminal setup to configure an AgentPark model provider.",
    )
    parser.add_argument("--discovery", action="store_true", help=argparse.SUPPRESS)


def run(args: argparse.Namespace) -> int:
    root = resolve_acp_workspace_root(args.workspace_root)
    os.environ["AGENTPARK_WORKSPACE_ROOT"] = str(root)
    if getattr(sys, "frozen", False):
        sys.path.append(str(root))
    # ConfigLoader must never discover configuration from the caller's project.
    if not os.environ.get("AGENTPARK_CONFIG_PATH", "").strip():
        os.environ["AGENTPARK_CONFIG_PATH"] = str(root / "config/modelProvider.json")
    if args.setup:
        return run_terminal_setup(root)
    output = sys.stdout.buffer
    sys.stdout = sys.stderr
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")

    from src.project_process_environment import apply_project_process_environment
    from .server import AgentServer

    apply_project_process_environment()
    server = AgentServer(output, graph_id=args.graph, discovery=args.discovery)
    server.serve(sys.stdin.buffer)
    return 0


def main() -> int:
    if sys.platform == "win32" and getattr(sys, "frozen", False) and not is_standalone_acp_binary():
        from src.windows_console import attach_redirected_pipes
        attach_redirected_pipes()
    parser = argparse.ArgumentParser(prog="agentpark-acp" if is_standalone_acp_binary() else "agentpark acp")
    add_arguments(parser)
    argv = sys.argv[2:] if getattr(sys, "frozen", False) and not is_standalone_acp_binary() else None
    return run(parser.parse_args(argv))
