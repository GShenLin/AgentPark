"""Child-process bootstrap templates, parent-death handle helpers, and output spill utilities for PTC."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import secrets

from src.long_term_memory.privacy import redact

TOOLS_CLIENT_MODULE = '''"""Host RPC client injected into AgentPark PTC Python kernels."""
import json
import os
import socket
import threading

_LOCK = threading.Lock()
_ADDR = os.environ["AGENTPARK_PTC_RPC_ADDR"]
_TOKEN = os.environ["AGENTPARK_PTC_RPC_TOKEN"]


def _connect():
    if _ADDR.startswith("unix:"):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(_ADDR[5:])
        return s
    host, port = _ADDR.rsplit(":", 1)
    return socket.create_connection((host, int(port)), timeout=60.0)


def call(tool_name: str, arguments: dict | None = None):
    payload = json.dumps({
        "token": _TOKEN,
        "tool": str(tool_name),
        "arguments": arguments if isinstance(arguments, dict) else {},
    }, ensure_ascii=False) + "\\n"
    with _LOCK:
        with _connect() as sock:
            sock.sendall(payload.encode("utf-8"))
            buf = bytearray()
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\\n" in chunk:
                    break
    resp = json.loads(buf.decode("utf-8").splitlines()[0])
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or "Host tool RPC failed")
    return resp.get("result")
'''

KERNEL_RUNNER_SCRIPT = r'''
import contextlib, io, json, os, sys, threading, traceback

SENTINEL = os.environ["AGENTPARK_PTC_SENTINEL"]
PARENT_HANDLE = int(os.environ.get("AGENTPARK_PTC_PARENT_HANDLE", "0") or "0")

if os.name == "nt" and PARENT_HANDLE:
    import ctypes
    _k32 = ctypes.windll.kernel32
    _k32.SetHandleInformation(PARENT_HANDLE, 1, 0)  # Clear HANDLE_FLAG_INHERIT
    def _watch_parent():
        _k32.WaitForSingleObject(PARENT_HANDLE, 0xFFFFFFFF)
        os._exit(0)
    threading.Thread(target=_watch_parent, daemon=True, name="ptc-parent-watchdog").start()

GLOBALS = {"__name__": "__main__"}
_MOD_MTIMES = {}

def _check_stale_modules():
    stale = []
    for name, mod in list(sys.modules.items()):
        spec = getattr(mod, "__spec__", None)
        origin = getattr(spec, "origin", None) if spec else None
        if not origin or not origin.endswith(".py") or not os.path.isfile(origin):
            continue
        if origin.startswith(sys.prefix) or origin.startswith(sys.base_prefix):
            continue
        try:
            mtime = os.stat(origin).st_mtime_ns
        except OSError:
            continue
        prev = _MOD_MTIMES.get(origin)
        if prev is None:
            _MOD_MTIMES[origin] = mtime
        elif prev != mtime:
            _MOD_MTIMES[origin] = mtime
            stale.append(name)
    return stale

_real_stdout = sys.stdout
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("cmd") == "shutdown":
        break
    cwd = req.get("cwd")
    if cwd and os.path.isdir(cwd):
        os.chdir(cwd)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ok, error = True, ""
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        try:
            exec(compile(req.get("code", ""), "<ptc_cell>", "exec"), GLOBALS, GLOBALS)
        except BaseException:
            ok = False
            error = traceback.format_exc()
    stale = _check_stale_modules()
    reply = json.dumps({
        "id": req.get("id"),
        "ok": ok,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
        "error": error,
        "stale_modules": stale,
    }, ensure_ascii=False).encode("utf-8")
    header = f"\n{SENTINEL} {len(reply)}\n".encode("utf-8")
    _real_stdout.buffer.write(header)
    _real_stdout.buffer.write(reply)
    _real_stdout.buffer.flush()
'''


def open_windows_parent_handle() -> int:
    if os.name != "nt":
        return 0
    k32 = ctypes.windll.kernel32
    synchronize = 0x00100000
    handle = k32.OpenProcess(synchronize, True, os.getpid())
    return int(handle or 0)


def close_windows_handle(handle: int) -> None:
    if os.name == "nt" and handle:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


def truncate_and_spill(text: str, *, limit: int, spill_dir: Path) -> tuple[str, str | None]:
    clean = redact(text)
    if len(clean) <= limit:
        return clean, None
    spill_dir.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    spill_path = spill_dir / f"ptc-stdout-{secrets.token_hex(6)}.log"
    fd = os.open(str(spill_path), flags, 0o600)
    try:
        os.write(fd, clean.encode("utf-8", errors="replace"))
    finally:
        os.close(fd)
    head = int(limit * 0.4)
    tail = limit - head
    snippet = clean[:head] + f"\n... <truncated; full output: {spill_path}> ...\n" + clean[-tail:]
    return snippet, str(spill_path)


__all__ = [
    "KERNEL_RUNNER_SCRIPT",
    "TOOLS_CLIENT_MODULE",
    "close_windows_handle",
    "open_windows_parent_handle",
    "truncate_and_spill",
]
