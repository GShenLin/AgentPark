from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Sequence

from src.packaged_restart import is_packaged_windows
from src.providers.curl_transport import CurlHttpTransport
from src.server_pid_file import get_server_pid_file_path
from src.workspace_settings import get_workspace_root, resolve_local_client_host


RESTART_EXIT_CODE = 43


def _runtime_root() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return get_workspace_root()


@dataclass(frozen=True)
class RestartLaunch:
    script_path: str
    pid: int
    label: str = ""

    def __post_init__(self) -> None:
        if not self.label:
            object.__setattr__(self, "label", restart_script_label(self.script_path))


def resolve_restart_script(root: str | None = None) -> str:
    runtime_root = os.path.abspath(root or _runtime_root())
    script_name = "Restart.bat" if os.name == "nt" else "Restart.sh"
    script_path = os.path.join(runtime_root, script_name)
    if not os.path.isfile(script_path):
        raise FileNotFoundError(f"{script_name} does not exist: {script_path}")
    return script_path


def restart_script_label(script_path: str) -> str:
    return os.path.basename(str(script_path or "").strip()) or "restart script"


def build_restart_command(script_path: str) -> Sequence[str]:
    if os.name == "nt":
        return ["cmd.exe", "/c", script_path]
    return [script_path]


def launch_restart_script() -> RestartLaunch:
    root = _runtime_root()
    if is_packaged_windows():
        with open(get_server_pid_file_path(root), encoding="utf-8") as handle:
            server = json.load(handle)
        if (server["app"] != "AgentPark" or server["kind"] != "fast_api_server"
                or os.path.normcase(os.path.abspath(server["workspace_root"])) != os.path.normcase(root)
                or os.path.normcase(server["executable"]) != os.path.normcase(sys.executable)):
            raise RuntimeError("The recorded server belongs to a different installation")
        host = resolve_local_client_host(server["host"])
        authority = f"[{host}]" if ":" in host else host
        url = f"http://{authority}:{server['port']}/api/system"
        transport = CurlHttpTransport()
        status = transport.request(url=f"{url}/status", trust_env=False).raise_for_status().json()
        if status["pid"] != server["pid"]:
            raise RuntimeError("The listener no longer belongs to the recorded AgentPark server")
        transport.request(url=f"{url}/restart/checkpoint", method="POST", trust_env=False).raise_for_status()
        reply = transport.request(url=f"{url}/restart", method="POST", trust_env=False).raise_for_status().json()
        return RestartLaunch(script_path=reply["script"], pid=reply["pid"], label=reply["label"])
    script_path = resolve_restart_script(root)
    popen_kwargs = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        list(build_restart_command(script_path)),
        cwd=root,
        **popen_kwargs,
    )
    return RestartLaunch(script_path=script_path, pid=int(proc.pid), label=restart_script_label(script_path))


def launch_restart_bat() -> RestartLaunch:
    return launch_restart_script()


__all__ = [
    "RESTART_EXIT_CODE",
    "RestartLaunch",
    "build_restart_command",
    "launch_restart_bat",
    "launch_restart_script",
    "resolve_restart_script",
    "restart_script_label",
]
