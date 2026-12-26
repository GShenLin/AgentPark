"""Entry point of the portable server. Keep the supervising process lightweight."""
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import traceback


def main():
    from src.runtime_environment import PROJECT_GOOGLE_CLOUD_LOCATION
    os.environ["GOOGLE_CLOUD_LOCATION"] = PROJECT_GOOGLE_CLOUD_LOCATION
    multiprocessing.freeze_support()
    args = sys.argv[1:]
    if args[:1] == ["acp"]:
        from src.acp_agent.launch import main as run_acp
        return run_acp()
    if args[:1] == ["process-broker"]:
        if sys.platform == "win32":
            from src.windows_console import attach_redirected_pipes
            attach_redirected_pipes()
        from src.process_broker.daemon import main as run_broker
        return run_broker(args[1:])
    # ACP and built-in MCP clients launch these stdio servers through
    # sys.executable, which points at this GUI executable in the portable distribution.
    stdio_modules = {
        "src.mcp.stdio_bridge": "src.mcp.stdio_bridge",
        "src.remote_workspace.mcp_stdio_server": "src.remote_workspace.mcp_stdio_server",
        "src.mcp.toolset_stdio_server": "src.mcp.toolset_stdio_server",
        "src.computer_use.mcp": "src.computer_use.mcp.server",
        "src.computer_use.complex_mcp": "src.computer_use.complex_mcp.server",
    }
    if len(args) == 2 and args[0] == "-m" and args[1] in stdio_modules:
        if sys.platform == "win32":
            from src.windows_console import attach_redirected_pipes
            attach_redirected_pipes()
        import importlib
        return importlib.import_module(stdio_modules[args[1]]).main()
    if sys.platform != "win32":
        from src.fast_api import main as run
        return run(args)
    if args == ["--restart"]:
        from src.windows_console import attach_cli_streams
        attach_cli_streams()
        from src.runtime_restart import launch_restart_script
        from src.startup_health import wait_for_server
        try:
            replacement = launch_restart_script()
            status = wait_for_server(Path(sys.executable).parent, replacement.pid)
        except Exception as exc:
            print(f"AgentPark restart failed: {exc}", file=sys.stderr)
            return 1
        print(f"AgentPark ready: PID={status['pid']}, instance={status['instance_id']}")
        return 0
    if args[:1] == ["--desktop-server"]:
        from src.windows_console import initialize_server_console
        try:
            initialize_server_console()
            from src.fast_api import main as run
            return run(args[1:])
        except (Exception, SystemExit) as exc:
            if isinstance(exc, SystemExit) and exc.code in (None, 0):
                return 0
            # The launcher/updater may have redirected its own streams elsewhere.
            directory = Path(sys.executable).parent / ".runtime"
            directory.mkdir(exist_ok=True)
            with (directory / "startup-errors.log").open("a", encoding="utf-8") as log:
                traceback.print_exc(file=log)
            return exc.code if isinstance(exc, SystemExit) and isinstance(exc.code, int) else 1
    if args[:1] and args[0] in {"doctor", "capabilities", "config", "chat", "--help", "-h"}:
        from src.windows_console import attach_cli_streams
        attach_cli_streams()
        from src.fast_api import main as run
        return run(args)
    # The GUI launcher opens no terminal tab. SW_HIDE also applies when the
    # worker allocates its own console, including after an unattended restart.
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    # A double-click has no arguments. Explicit server and maintenance launches
    # keep the window policy requested by their caller.
    server_args = args or ["--open-workspace"]
    code = subprocess.call([sys.executable, "--desktop-server", *server_args], startupinfo=startup)
    if code:
        detail = f"AgentPark exited with code {code}.\n{Path(sys.executable).parent / '.runtime/startup-errors.log'}"
        if sys.stderr is not None:
            print(detail, file=sys.stderr)
        elif "AGENTPARK_RESTART_LISTENER" not in os.environ:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, detail, "AgentPark", 0x10)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
