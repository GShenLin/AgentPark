"""Launch the native agent without a web server, console window or HTTP listener."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from src.workspace_settings import get_workspace_root


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--graph", default="default", help="Project scope for AgentPark ACP session history.")
    parser.add_argument("--workspace-root", help="AgentPark installation and settings directory.")
    parser.add_argument("--discovery", action="store_true", help=argparse.SUPPRESS)


def run(args: argparse.Namespace) -> int:
    if args.workspace_root:
        root = Path(args.workspace_root).resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(str(root))
        os.environ["AGENTPARK_WORKSPACE_ROOT"] = str(root)
    if getattr(sys, "frozen", False):
        sys.path.append(get_workspace_root())
    # ConfigLoader must never discover configuration from the caller's project.
    if not os.environ.get("AGENTPARK_CONFIG_PATH", "").strip():
        os.environ["AGENTPARK_CONFIG_PATH"] = str(Path(get_workspace_root()) / "config/modelProvider.json")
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
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        from src.windows_console import attach_redirected_pipes
        attach_redirected_pipes()
    parser = argparse.ArgumentParser(prog="agentpark acp")
    add_arguments(parser)
    return run(parser.parse_args(sys.argv[2:] if getattr(sys, "frozen", False) else None))
