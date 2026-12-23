"""OS-specific child process spawn, job/group termination, and daemon launch helpers."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any

from src.harness.file_lock import file_lease
from src.harness.process import stop_process
from .protocol import broker_log_path


def resume_windows_process(process_handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes, resume.restype = [wintypes.HANDLE], ctypes.c_long
    status = resume(int(process_handle))
    if status != 0:
        raise OSError(f"NtResumeProcess failed with NTSTATUS {status:#x}")


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and int(code.value) == 259)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def spawn_owned_process(
    *,
    argv: list[str],
    cwd: str,
    env: dict[str, str] | None,
    installation_lock_paths: Any,
) -> tuple[subprocess.Popen[bytes], Any, ExitStack]:
    """Spawn a child process atomically inside an OS Job (Windows) or process group (POSIX) with installation leases."""
    leases = ExitStack()
    job = None
    process: subprocess.Popen[bytes] | None = None
    try:
        if isinstance(installation_lock_paths, list):
            for raw_path in installation_lock_paths:
                if isinstance(raw_path, str) and raw_path.strip():
                    leases.enter_context(file_lease(Path(raw_path), exclusive=False))
        if os.name == "nt":
            from src.harness.windows_job import WindowsJob
            job = WindowsJob()
            flags = subprocess.CREATE_NO_WINDOW | 0x00000004  # CREATE_SUSPENDED
        else:
            flags = 0
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=-1,
            creationflags=flags,
            start_new_session=os.name != "nt",
        )
        if job is not None:
            job.assign(int(process._handle))
            resume_windows_process(int(process._handle))
        return process, job, leases
    except BaseException:
        if process is not None:
            stop_process(process)
        if job is not None:
            job.close()
        leases.close()
        raise


def terminate_owned_process(
    process: subprocess.Popen[bytes],
    job: Any,
    leases: ExitStack,
    *,
    stdin_worker_alive: bool,
    graceful_timeout: float,
) -> None:
    """Terminate an owned child process tree, closing its Windows Job or killing its POSIX process group."""
    try:
        if not stdin_worker_alive:
            process.wait(timeout=max(0.0, float(graceful_timeout)))
        else:
            stop_process(process)
    except subprocess.TimeoutExpired:
        stop_process(process)
    finally:
        if job is not None:
            job.close()
        elif os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        leases.close()


def launch_broker_daemon_process(workspace_root: str) -> None:
    """Launch a detached Process Broker daemon subprocess for workspace_root."""
    runtime_dir = os.path.join(workspace_root, ".runtime")
    os.makedirs(runtime_dir, exist_ok=True)
    log_path = broker_log_path(workspace_root)
    if getattr(sys, "frozen", False):
        argv = [sys.executable, "process-broker", "--workspace-root", workspace_root]
    else:
        argv = [sys.executable, "-m", "src.process_broker.daemon", "--workspace-root", workspace_root]
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    existing_pythonpath = env.get("PYTHONPATH", "")
    if not getattr(sys, "frozen", False):
        parts = [p for p in existing_pythonpath.split(os.pathsep) if p]
        if repo_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([repo_root, *parts]) if parts else repo_root

    popen_kwargs: dict[str, Any] = {
        "cwd": workspace_root,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # Do not combine DETACHED_PROCESS with CREATE_NO_WINDOW: the flags are
        # mutually exclusive on Windows, and detaching a .venv launcher stub
        # causes its child python.exe to allocate a visible blank console window.
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(log_path, "ab") as log_file:
        subprocess.Popen(argv, stdout=log_file, stderr=log_file, **popen_kwargs)
