import argparse
import logging
import os
import sys
import threading
import traceback
from copy import deepcopy

import uvicorn
from uvicorn.config import LOGGING_CONFIG

from src.project_process_environment import apply_project_process_environment
from src.packaged_restart import is_packaged_windows, wait_for_previous_server
from src.runtime_supervision import runtime_supervisor
from src.desktop_runtime import DesktopServer
from src.server_pid_file import get_server_pid_file_path, remove_server_pid_file, server_instance_lock, write_server_pid_file
from src.web_backend import create_app
from src.node_storage import runtime_paths
from src.workspace_session_shutdown import start_workspace_session_shutdown
from src.windows_parent_monitor import start_env_parent_exit_monitor
from src.windows_parent_monitor import start_frozen_parent_exit_monitor
from src.workspace_settings import find_available_server_port, get_workspace_root, read_server_settings, read_storage_settings


class Ignore200OKFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and args:
                status = args[-1]
                if isinstance(status, int) and status == 200:
                    return False
        except Exception:
            return True
        return True


def _build_uvicorn_log_config() -> dict:
    cfg = deepcopy(LOGGING_CONFIG)
    cfg.setdefault("filters", {})
    cfg["filters"]["ignore_200_ok"] = {"()": Ignore200OKFilter}

    access_logger = cfg.get("loggers", {}).get("uvicorn.access")
    if isinstance(access_logger, dict):
        filters = access_logger.get("filters")
        if not isinstance(filters, list):
            filters = []
        if "ignore_200_ok" not in filters:
            filters.append("ignore_200_ok")
        access_logger["filters"] = filters

    return cfg


def _run_server(app, *, host: str, port: int, log_config: dict, open_workspace: bool) -> None:
    runtime_supervisor.configure_listener(host, port)
    runtime_supervisor.start()
    runtime_supervisor.record("uvicorn_run_entered", host=host, port=port)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        reload=False,
        workers=1,
        log_config=log_config,
    )
    server = DesktopServer(config, open_workspace=open_workspace)
    exit_requested = threading.Event()
    force_exit_scheduled = threading.Event()

    def _schedule_force_exit(reason: str) -> None:
        if force_exit_scheduled.is_set():
            return
        force_exit_scheduled.set()

        def force_exit() -> None:
            print(f"[server] force exit after graceful shutdown timeout: {reason}", file=sys.stderr)
            try:
                remove_server_pid_file(get_server_pid_file_path(), expected_pid=os.getpid())
            except Exception as exc:
                print(f"[server] force exit pid cleanup failed: {exc}", file=sys.stderr)
            try:
                sys.stderr.flush()
                sys.stdout.flush()
            except Exception:
                pass
            os._exit(0)

        timer = threading.Timer(5.0, force_exit)
        timer.daemon = True
        timer.start()

    def _request_exit(reason: str = "server exit requested") -> None:
        if not exit_requested.is_set():
            exit_requested.set()
            print(f"[server] {reason}", file=sys.stderr)
        server.should_exit = True
        _schedule_force_exit(reason)

    def _request_workspace_exit(reason: str = "workspace session exit requested") -> None:
        app.state.workspace_exit_requested = True
        if not exit_requested.is_set():
            exit_requested.set()
            print(f"[server] {reason}", file=sys.stderr)
            try:
                result = start_workspace_session_shutdown(reason=reason)
                print(f"[server] workspace shutdown started: {result}", file=sys.stderr)
            except Exception as exc:
                print(f"[server] workspace shutdown start failed: {exc}", file=sys.stderr)
        server.should_exit = True
        _schedule_force_exit(reason)

    app.state.request_server_exit = _request_exit
    app.state.request_workspace_exit = _request_workspace_exit
    app.state.workspace_exit_requested = False
    start_frozen_parent_exit_monitor(exit_func=_request_exit)
    start_env_parent_exit_monitor(exit_func=_request_exit)
    try:
        server.run()
    except BaseException as exc:
        runtime_supervisor.record(
            "uvicorn_run_failed",
            level="error",
            exception_type=type(exc).__name__,
            exception=str(exc),
            traceback="".join(traceback.format_exception(exc)),
        )
        raise
    finally:
        runtime_supervisor.record(
            "uvicorn_run_returned",
            should_exit=server.should_exit,
            force_exit=server.force_exit,
            started=server.started,
            threads=runtime_supervisor.thread_snapshot(),
        )
        runtime_supervisor.stop(reason="uvicorn server.run returned")
        print("[server] uvicorn server.run returned", file=sys.stderr)


def main(argv=None):
    if is_packaged_windows():
        wait_for_previous_server()
    if getattr(sys, "frozen", False):
        # External plugins can import sibling modules from the release directory.
        sys.path.append(get_workspace_root())
    apply_project_process_environment()
    argv = list(argv or [])
    if argv and argv[0] == "process-broker":
        from src.process_broker.daemon import main as broker_main

        raise SystemExit(broker_main(argv[1:]))
    if argv and argv[0] in {"doctor", "capabilities", "config", "chat", "acp"}:
        from src.cli import main as cli_main

        raise SystemExit(cli_main(argv))

    server_settings = read_server_settings()
    preserve_listener = os.environ.pop("AGENTPARK_RESTART_LISTENER", "") == "1"
    if preserve_listener:
        server_settings = {
            **server_settings,
            "host": os.environ["AGENTPARK_SERVER_HOST"],
            "port": int(os.environ["AGENTPARK_SERVER_PORT"]),
        }
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", type=str, default=server_settings["host"])
    parser.add_argument("--port", type=int, default=server_settings["port"])
    parser.add_argument("--workspace-root", type=str, default="")
    window_options = parser.add_mutually_exclusive_group()
    window_options.add_argument("--open-workspace", action="store_true", help="Open the Windows desktop workspace on startup")
    window_options.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.workspace_root:
        expected_root = os.path.abspath(get_workspace_root())
        provided_root = os.path.abspath(args.workspace_root)
        if os.path.normcase(provided_root) != os.path.normcase(expected_root):
            raise ValueError(f"--workspace-root must match the resolved workspace root: {expected_root}")
    with server_instance_lock(get_workspace_root()):
        _serve_workspace(args, preserve_listener)


def _serve_workspace(args: argparse.Namespace, preserve_listener: bool) -> None:
    from src.context_compaction_migration import migrate_workspace_compaction
    backups = migrate_workspace_compaction()
    if backups:
        print(f"[server] context compaction settings migrated; backups: {', '.join(backups)}")
    actual_port = args.port if preserve_listener else find_available_server_port(args.host, args.port)
    if actual_port != int(args.port):
        print(f"[server] preferred port {args.port} unavailable, using {actual_port}")
    os.environ["AGENTPARK_SERVER_HOST"] = str(args.host)
    os.environ["AGENTPARK_SERVER_PORT"] = str(actual_port)
    runtime_paths.configure_graphs_dir(read_storage_settings()["memories_root"])
    pid_path = write_server_pid_file(args.host, actual_port)
    print(f"[server] pid file: {pid_path}")
    _run_server(
        create_app(server_port=actual_port),
        host=args.host,
        port=actual_port,
        log_config=_build_uvicorn_log_config(),
        open_workspace=args.open_workspace,
    )


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    main(sys.argv[1:])
