"""Launch the native agent without a web server, console window or HTTP listener."""
from __future__ import annotations

import argparse
import ctypes
import io
import os
from pathlib import Path
import sys
from typing import BinaryIO

from .auth import is_standalone_acp_binary, resolve_acp_workspace_root, run_terminal_setup


def _detach_rpc_stdin() -> tuple[BinaryIO, bool]:
    """Move the ACP JSON-RPC stdin stream off fd 0 / STD_INPUT_HANDLE.

    On Windows, native DLL initializers (such as OpenBLAS/libgfortran loaded
    by numpy in a worker thread) query fd 0 / STD_INPUT_HANDLE while the main
    thread is blocked in ReadFile on a synchronous anonymous pipe, causing a
    permanent kernel deadlock. Detaching the RPC pipe to a private
    non-inheritable fd and pointing fd 0 / STD_INPUT_HANDLE to os.devnull
    prevents both DLL init deadlocks and accidental child reads from the RPC
    stream.
    """
    raw_stream = sys.stdin.buffer
    try:
        raw_fd = raw_stream.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError):
        return raw_stream, False
    private_fd = os.dup(raw_fd)
    try:
        os.set_inheritable(private_fd, False)
        devnull_fd = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(devnull_fd, raw_fd)
        finally:
            os.close(devnull_fd)
        if sys.platform == "win32":
            import msvcrt

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.SetStdHandle.argtypes = (ctypes.c_ulong, ctypes.c_void_p)
            kernel32.SetStdHandle.restype = ctypes.c_int
            if not kernel32.SetStdHandle(
                ctypes.c_ulong(-10 & 0xFFFFFFFF),
                ctypes.c_void_p(msvcrt.get_osfhandle(raw_fd)),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        return os.fdopen(private_fd, "rb"), True
    except Exception:
        os.close(private_fd)
        raise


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
    rpc_input, owns_input = _detach_rpc_stdin()

    from src.project_process_environment import apply_project_process_environment
    from .server import AgentServer

    apply_project_process_environment()
    server = AgentServer(output, graph_id=args.graph, discovery=args.discovery)
    try:
        server.serve(rpc_input)
    finally:
        if owns_input:
            rpc_input.close()
    return 0


def main() -> int:
    if sys.platform == "win32" and getattr(sys, "frozen", False) and not is_standalone_acp_binary():
        from src.windows_console import attach_redirected_pipes
        attach_redirected_pipes()
    parser = argparse.ArgumentParser(prog="agentpark-acp" if is_standalone_acp_binary() else "agentpark acp")
    add_arguments(parser)
    argv = sys.argv[2:] if getattr(sys, "frozen", False) and not is_standalone_acp_binary() else None
    return run(parser.parse_args(argv))
