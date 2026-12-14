from __future__ import annotations

import contextlib
import ctypes
import json
import os
from dataclasses import dataclass
from typing import Iterator

from src.file_transaction import atomic_write_text
from src.node_storage import runtime_paths
from src.windows_console import (
    SW_HIDE, SW_RESTORE, is_window as _is_window, is_window_visible as _is_window_visible,
    resolve_console_window as _resolve_console_window_handle, show_window as _show_window,
)

CLI_WINDOW_STATE_NAME = "agentpark-cli-window.json"
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


@dataclass(frozen=True)
class CompanionCliWindowStatus:
    running: bool
    visible: bool
    pid: int = 0
    handle: int = 0


def cli_window_state_path() -> str:
    return os.path.join(runtime_paths._get_runtime_root(), ".runtime", CLI_WINDOW_STATE_NAME)


def register_companion_cli_window(*, start_hidden: bool = False) -> CompanionCliWindowStatus:
    if os.name != "nt":
        return CompanionCliWindowStatus(running=True, visible=True, pid=os.getpid())
    handle = _resolve_console_window_handle()
    if handle <= 0:
        raise RuntimeError("Companion CLI is not attached to a Windows console window")
    if start_hidden:
        _show_window(handle, SW_HIDE)
    state = {
        "pid": os.getpid(),
        "handle": str(handle),
        "workspace_root": os.path.abspath(runtime_paths._get_runtime_root()),
    }
    path = cli_window_state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return CompanionCliWindowStatus(running=True, visible=_is_window_visible(handle), pid=os.getpid(), handle=handle)


def unregister_companion_cli_window() -> None:
    path = cli_window_state_path()
    state = _read_state(path)
    if state is None or state["pid"] != os.getpid():
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        return


def get_companion_cli_window_status() -> CompanionCliWindowStatus:
    if os.name != "nt":
        return CompanionCliWindowStatus(running=False, visible=False)
    state = _read_state(cli_window_state_path())
    if state is None:
        return CompanionCliWindowStatus(running=False, visible=False)
    pid = state["pid"]
    handle = state["handle"]
    if not _process_alive(pid) or not _is_window(handle):
        return CompanionCliWindowStatus(running=False, visible=False)
    return CompanionCliWindowStatus(
        running=True,
        visible=_is_window_visible(handle),
        pid=pid,
        handle=handle,
    )


def hide_companion_cli_window() -> None:
    status = get_companion_cli_window_status()
    if not status.running:
        raise RuntimeError("Companion CLI window is not running")
    _show_window(status.handle, SW_HIDE)


def show_companion_cli_window() -> None:
    status = get_companion_cli_window_status()
    if not status.running:
        raise RuntimeError("Companion CLI window is not running")
    _show_window(status.handle, SW_RESTORE)


@contextlib.contextmanager
def companion_cli_window_session(*, start_hidden: bool) -> Iterator[CompanionCliWindowStatus]:
    status = register_companion_cli_window(start_hidden=start_hidden)
    try:
        yield status
    finally:
        unregister_companion_cli_window()


def _read_state(path: str) -> dict[str, int] | None:
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            payload = json.load(handle)
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    expected_root = os.path.normcase(os.path.abspath(runtime_paths._get_runtime_root()))
    payload_root = os.path.normcase(os.path.abspath(str(payload.get("workspace_root") or "")))
    if payload_root != expected_root:
        return None
    try:
        pid = int(payload.get("pid") or 0)
        window_handle = int(payload.get("handle") or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0 or window_handle <= 0:
        return None
    return {"pid": pid, "handle": window_handle}


def _process_alive(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return False
    kernel32.CloseHandle(process)
    return True


__all__ = [
    "CompanionCliWindowStatus",
    "cli_window_state_path",
    "companion_cli_window_session",
    "get_companion_cli_window_status",
    "hide_companion_cli_window",
    "show_companion_cli_window",
]
