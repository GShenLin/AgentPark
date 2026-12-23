from __future__ import annotations

import ctypes
import os
import subprocess
from types import SimpleNamespace

import pytest

from src.process_broker import os_child
from src.process_broker.client import ProcessBrokerClient


def test_launch_broker_daemon_windows_flags_exclude_detached_process(tmp_path, monkeypatch):
    captured: dict[str, object] = {}

    def fake_popen(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["kwargs"] = dict(kwargs)
        return SimpleNamespace(pid=12345)

    monkeypatch.setattr(os_child.os, "name", "nt")
    monkeypatch.setattr(os_child.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(os_child.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(os_child.subprocess, "DETACHED_PROCESS", 0x00000008, raising=False)
    monkeypatch.setattr(os_child.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, raising=False)

    os_child.launch_broker_daemon_process(str(tmp_path))

    flags = captured["kwargs"]["creationflags"]
    assert flags & 0x08000000  # CREATE_NO_WINDOW
    assert flags & 0x00000200  # CREATE_NEW_PROCESS_GROUP
    assert not (flags & 0x00000008)  # must NOT set DETACHED_PROCESS


@pytest.mark.skipif(os.name != "nt", reason="Windows console visibility check")
def test_launch_broker_daemon_windows_creates_no_visible_window(tmp_path):
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    def visible_windows_for_pid(target_pid: int) -> list[tuple[int, str]]:
        found: list[tuple[int, str]] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == target_pid:
                    title = ctypes.create_unicode_buffer(256)
                    user32.GetWindowTextW(hwnd, title, 256)
                    found.append((int(hwnd), title.value))
            return True

        user32.EnumWindows(enum_proc(callback), 0)
        return found

    client = ProcessBrokerClient(str(tmp_path), auto_launch=True)
    try:
        endpoint = client.ensure_endpoint()
        assert client.ping()["ok"] is True
        assert visible_windows_for_pid(endpoint.pid) == []
    finally:
        client.shutdown_broker(timeout=10.0)
