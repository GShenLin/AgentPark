import os
import subprocess
import sys
import threading
import uuid

from fastapi import FastAPI, HTTPException, Request
from starlette.requests import HTTPConnection

from src.provider_options import build_provider_support_list
from src.packaged_restart import is_packaged_windows, launch_replacement
from src.runtime_restart import (
    build_restart_command,
    resolve_restart_script,
    restart_script_label,
)

from .domain_base import DomainBase
from .request_access import has_owner_access
from src.node_storage.runtime_paths import _get_runtime_root
from .system_file_api import FileSystemApiMixin


SERVER_INSTANCE_ID = uuid.uuid4().hex


class SystemApiDomain(FileSystemApiMixin, DomainBase):
    def __init__(self, core, *dependencies):
        super().__init__(core, *dependencies)
        self._restart_lock = threading.Lock()
        self._replacement_pid = None

    def server_status(self, request: Request = None):
        status = {"ok": True, "instance_id": SERVER_INSTANCE_ID, "pid": os.getpid()}
        if request is not None and os.name == "nt":
            status["tray_connected"] = request.app.state.desktop_tray.connected
        return status

    def checkpoint_restart(self, request: Request):
        if not has_owner_access(request):
            raise HTTPException(status_code=403, detail="restart checkpoint is only available locally")
        try:
            return self.core.restart_recovery.capture_running_nodes()
        except Exception as e:
            raise HTTPException(status_code=409, detail=str(e))

    def restart_server(self, connection: HTTPConnection):
        runtime_root = _get_runtime_root()
        try:
            if is_packaged_windows():
                with self._restart_lock:
                    if self._replacement_pid is None:
                        exit_server = connection.app.state.request_server_exit
                        self._replacement_pid = launch_replacement()
                        # Let the HTTP or tray channel deliver its acknowledgement.
                        timer = threading.Timer(0.2, exit_server, args=("restart requested",))
                        timer.daemon = True
                        timer.start()
                    return {"ok": True, "script": sys.executable, "label": os.path.basename(sys.executable),
                            "pid": self._replacement_pid, "instance_id": SERVER_INSTANCE_ID}
            restart_path = resolve_restart_script(runtime_root)
            restart_env = dict(os.environ, AGENTPARK_RESTART_LISTENER="1")
            if os.name == "nt":
                # The launcher acknowledges the independent worker, not server readiness.
                request_id = uuid.uuid4().hex
                restart_env["AGENTPARK_RESTART_REQUEST"] = request_id
                log_dir = os.path.join(runtime_root, ".runtime")
                os.makedirs(log_dir, exist_ok=True)
                with open(os.path.join(log_dir, "restart.log"), "ab", buffering=0) as log:
                    subprocess.run(
                        ["cmd.exe", "/d", "/c", "Restart.bat"], cwd=runtime_root,
                        close_fds=True, env=restart_env, check=True,
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
                    )
                return {"ok": True, "script": restart_path, "label": restart_script_label(restart_path),
                        "instance_id": SERVER_INSTANCE_ID, "restart_request": request_id}
            else:
                log_dir = os.path.join(runtime_root, ".runtime")
                os.makedirs(log_dir, exist_ok=True)
                with open(os.path.join(log_dir, "restart.log"), "ab", buffering=0) as log:
                    subprocess.Popen(
                        [*build_restart_command(restart_path), "server"],
                        cwd=runtime_root,
                        start_new_session=True,
                        env=restart_env,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
        return {"ok": True, "script": restart_path, "label": restart_script_label(restart_path), "instance_id": SERVER_INSTANCE_ID}

    def exit_server(self, request: Request):
        return self.request_workspace_exit(request.app, reason="exit requested by Settings")

    def request_workspace_exit(self, app: FastAPI, *, reason: str):
        exit_func = getattr(app.state, "request_workspace_exit", None)
        if not callable(exit_func):
            raise HTTPException(status_code=500, detail="workspace exit hook is not available")

        def request_exit() -> None:
            exit_func(reason)

        timer = threading.Timer(0.2, request_exit)
        timer.daemon = True
        timer.start()
        return {"ok": True}

    def list_providers(self, request: Request = None):
        return {
            "providers": build_provider_support_list(
                include_private=has_owner_access(request),
            )
        }


__all__ = ["SystemApiDomain"]
