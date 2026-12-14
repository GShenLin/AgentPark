"""Start a new Windows server after the previous listener releases its port."""
import os
import subprocess
import sys
from pathlib import Path


def is_packaged_windows() -> bool:
    return sys.platform == "win32" and getattr(sys, "frozen", False)


def launch_replacement() -> int:
    root = Path(sys.executable).parent
    env = dict(
        os.environ,
        PYINSTALLER_RESET_ENVIRONMENT="1",
        AGENTPARK_RESTART_LISTENER="1",
        AGENTPARK_RESTART_PREVIOUS_PID=str(os.getpid()),
    )
    with (root / ".runtime" / "restart.log").open("ab", buffering=0) as log:
        process = subprocess.Popen(
            [sys.executable, "--no-browser"], cwd=root, env=env, close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        )
    return process.pid


def wait_for_previous_server() -> None:
    previous_pid = os.environ.pop("AGENTPARK_RESTART_PREVIOUS_PID", "")
    if not previous_pid:
        return
    import _winapi

    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, int(previous_pid))
    except OSError as exc:
        if exc.winerror == 87:  # ERROR_INVALID_PARAMETER: PID has already exited.
            return
        raise
    try:
        if _winapi.WaitForSingleObject(handle, 30_000) != _winapi.WAIT_OBJECT_0:
            raise TimeoutError(f"Previous AgentPark server (PID {previous_pid}) did not exit")
    finally:
        _winapi.CloseHandle(handle)
