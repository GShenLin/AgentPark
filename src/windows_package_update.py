"""Local one-click Windows updates. The worker outlives the server restart."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import uuid

from fastapi import HTTPException, Request
from src.packaged_restart import is_packaged_windows
from src.web_backend.request_access import is_local_desktop_request

WINDOWS_BUILD = 2026120603
_start_lock = threading.Lock()


def _windows_update_modules():
    from scripts.windows_update import job as job_mod
    from scripts.windows_update import manifest as manifest_mod
    return job_mod, manifest_mod


def _alive(pid):
    import _winapi
    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    except OSError as exc:
        if exc.winerror == 87:
            return False
        raise
    try:
        return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
    finally:
        _winapi.CloseHandle(handle)


def _job(state):
    job_mod, manifest_mod = _windows_update_modules()
    active = manifest_mod.safe_path(state, "active.json")
    if not active.exists():
        return None
    job = json.loads(active.read_bytes())
    path = job_mod.status_path(state, job["id"])
    status = json.loads(path.read_bytes())
    if status["phase"] not in job_mod.TERMINAL and not _alive(job["pid"]):
        # Re-read after observing process exit; its last write precedes exit.
        status = json.loads(path.read_bytes())
        if status["phase"] not in job_mod.TERMINAL:
            status = {"phase": "failed", "error": "更新进程已退出，请重试。"}
    return {"id": job["id"], **status}


def update_info(request: Request):
    available = is_packaged_windows() and is_local_desktop_request(request)
    if not available:
        return {"available": False, "version": WINDOWS_BUILD if is_packaged_windows() else None, "job": None}
    _, manifest_mod = _windows_update_modules()
    state = manifest_mod.safe_path(Path(sys.executable).parent, ".agentpark-update")
    return {"available": True, "version": WINDOWS_BUILD, "job": _job(state)}


def install_update(request: Request):
    if not is_local_desktop_request(request):
        raise HTTPException(403, "Software updates require a local desktop session")
    if not is_packaged_windows():
        raise HTTPException(409, "Software updates require a Windows release")
    job_mod, manifest_mod = _windows_update_modules()
    root = Path(sys.executable).parent
    state = manifest_mod.safe_path(root, ".agentpark-update")
    with _start_lock:
        current = _job(state)
        if current and current["phase"] not in job_mod.TERMINAL:
            return current
        helper = manifest_mod.safe_path(root, "AgentParkUpdater.exe")
        checksum = manifest_mod.digest(helper)
        installed = manifest_mod.safe_path(state, "installed.json")
        if installed.is_file():
            release = manifest_mod.verified(json.loads(installed.read_bytes()))
            if release["files"][helper.name]["sha256"] != checksum:
                raise HTTPException(409, "AgentParkUpdater.exe failed release verification")
        # Windows locks an executing image. Run a separate copy before replacing the installed updater.
        runner = manifest_mod.safe_path(state, "runner/" + checksum + ".exe")
        runner.parent.mkdir(parents=True, exist_ok=True)
        if not runner.is_file() or manifest_mod.digest(runner) != checksum:
            tmp = runner.with_suffix("." + uuid.uuid4().hex + ".tmp")
            try:
                shutil.copyfile(helper, tmp)
                if manifest_mod.digest(tmp) != checksum:
                    raise OSError("Updater changed during copy")
                os.replace(tmp, runner)
            finally:
                tmp.unlink(missing_ok=True)
        job_id = uuid.uuid4().hex
        manifest_mod.atomic_json(job_mod.status_path(state, job_id), {"phase": "checking"})
        with manifest_mod.safe_path(state, "one-click.log").open("ab") as log:
            proc = subprocess.Popen([str(runner), "--root", str(root), "--job", job_id], cwd=root,
                env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"), creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, close_fds=True)
        manifest_mod.atomic_json(state / "active.json", {"id": job_id, "pid": proc.pid})
        return {"id": job_id, "phase": "checking"}
