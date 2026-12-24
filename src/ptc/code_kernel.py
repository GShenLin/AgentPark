"""Persistent Programmatic Tool Calling (PTC) Python kernel with CellAuthority & Windows watchdog."""
from __future__ import annotations

from collections.abc import Callable
import contextvars
from dataclasses import dataclass
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Any

from src.long_term_memory.privacy import redact
from .env_policy import build_scrubbed_kernel_env
from .kernel_worker import (
    KERNEL_RUNNER_SCRIPT,
    TOOLS_CLIENT_MODULE,
    assign_process_to_windows_job,
    close_windows_handle,
    create_windows_kill_job,
    open_windows_parent_handle,
    terminate_and_close_windows_job,
    truncate_and_spill,
)

DEFAULT_MAX_TOOL_CALLS = 50
DEFAULT_CELL_TIMEOUT_SECONDS = 60.0
MAX_STDOUT_CHARS = 50_000
MAX_STDERR_CHARS = 10_000


@dataclass(frozen=True)
class CellResult:
    ok: bool
    stdout: str
    stderr: str
    error: str
    tool_calls_used: int
    stale_modules: tuple[str, ...] = ()
    stdout_spill_path: str | None = None


class _CellAuthority:
    """Per-cell authority handle; retired in finally so leaked threads cannot invoke host tools."""

    def __init__(
        self,
        *,
        dispatcher: Callable[[str, dict[str, Any]], Any],
        allowed_tools: frozenset[str],
        max_tool_calls: int,
        ctx: contextvars.Context,
    ) -> None:
        self._dispatcher = dispatcher
        self._allowed_tools = allowed_tools
        self._max_tool_calls = max(0, int(max_tool_calls))
        self._ctx = ctx
        self._lock = threading.Lock()
        self._retired = False
        self.calls_used = 0

    def retire(self) -> None:
        with self._lock:
            self._retired = True

    def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        with self._lock:
            if self._retired:
                raise PermissionError("Cell authority has retired; background calls after cell exit are blocked.")
            if tool_name not in self._allowed_tools:
                raise PermissionError(f"Tool {tool_name!r} is not in this kernel's allowed_tools whitelist.")
            if self.calls_used >= self._max_tool_calls:
                raise PermissionError(f"Exceeded per-cell tool call budget ({self._max_tool_calls}).")
            self.calls_used += 1
        return self._ctx.run(self._dispatcher, tool_name, arguments)


class PersistentCodeKernel:
    """Persistent secret-scrubbed Python kernel with authenticated host-tool RPC & auto-reap."""

    def __init__(
        self,
        *,
        allowed_tools: set[str] | frozenset[str],
        tool_dispatcher: Callable[[str, dict[str, Any]], Any],
        cwd: str | Path | None = None,
        python_executable: str | None = None,
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
    ) -> None:
        self.allowed_tools = frozenset(allowed_tools)
        self._dispatcher = tool_dispatcher
        self.cwd = str(Path(cwd).resolve()) if cwd else os.getcwd()
        self.python_executable = python_executable or sys.executable
        self.max_tool_calls = max(1, int(max_tool_calls))

        self._tmpdir = Path(tempfile.mkdtemp(prefix="agentpark_ptc_"))
        self._token = secrets.token_urlsafe(32)
        self._sentinel = f"@@AP-PTC-{secrets.token_hex(8)}@@"
        self._authority_lock = threading.Lock()
        self._active_authority: _CellAuthority | None = None
        self._exec_lock = threading.Lock()
        self._closed = False
        self._parent_handle = 0
        self._job_handle = 0

        (self._tmpdir / "agentpark_tools.py").write_text(TOOLS_CLIENT_MODULE, encoding="utf-8")
        (self._tmpdir / "_runner.py").write_text(KERNEL_RUNNER_SCRIPT, encoding="utf-8")

        self._rpc_sock, self._rpc_addr = self._bind_rpc_socket()
        self._rpc_thread = threading.Thread(target=self._serve_rpc, daemon=True, name="ap-ptc-rpc")
        self._rpc_thread.start()
        self._proc = self._spawn_kernel()

    def _bind_rpc_socket(self) -> tuple[socket.socket, str]:
        if os.name != "nt" and hasattr(socket, "AF_UNIX"):
            sock_path = str(self._tmpdir / "rpc.sock")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(sock_path)
            os.chmod(sock_path, 0o600)
            sock.listen(8)
            sock.settimeout(0.2)
            return sock, f"unix:{sock_path}"
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
        sock.listen(8)
        sock.settimeout(0.2)
        return sock, f"{host}:{port}"

    def _spawn_kernel(self) -> subprocess.Popen[bytes]:
        self._parent_handle = open_windows_parent_handle()
        env = build_scrubbed_kernel_env(extra={
            "PYTHONPATH": str(self._tmpdir),
            "AGENTPARK_PTC_RPC_ADDR": self._rpc_addr,
            "AGENTPARK_PTC_RPC_TOKEN": self._token,
            "AGENTPARK_PTC_SENTINEL": self._sentinel,
            "AGENTPARK_PTC_PARENT_HANDLE": str(self._parent_handle),
        })
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": self.cwd,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if self._parent_handle:
                si = subprocess.STARTUPINFO()
                si.lpAttributeList = {"handle_list": [self._parent_handle]}
                kwargs["startupinfo"] = si
                kwargs["close_fds"] = True
        proc = subprocess.Popen([self.python_executable, "-u", str(self._tmpdir / "_runner.py")], **kwargs)
        if os.name == "nt":
            self._job_handle = create_windows_kill_job()
            if self._job_handle:
                proc_handle = int(getattr(proc, "_handle", 0) or 0)
                if not assign_process_to_windows_job(self._job_handle, proc_handle):
                    close_windows_handle(self._job_handle)
                    self._job_handle = 0
        return proc

    def _serve_rpc(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._rpc_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    raw = self._read_line(conn)
                    req = json.loads(raw.decode("utf-8"))
                    if not hmac.compare_digest(str(req.get("token") or ""), self._token):
                        reply = {"ok": False, "error": "Unauthorized RPC token"}
                    else:
                        with self._authority_lock:
                            auth = self._active_authority
                        if auth is None:
                            reply = {"ok": False, "error": "No active cell authority"}
                        else:
                            result = auth.invoke(str(req.get("tool") or ""), req.get("arguments") or {})
                            reply = {"ok": True, "result": result}
                except Exception as exc:
                    reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                try:
                    conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass

    @staticmethod
    def _read_line(conn: socket.socket) -> bytes:
        buf = bytearray()
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        return bytes(buf)

    def run_cell(self, code: str, *, cwd: str | None = None, timeout: float = DEFAULT_CELL_TIMEOUT_SECONDS) -> CellResult:
        with self._exec_lock:
            if self._closed or self._proc.poll() is not None:
                raise RuntimeError("PTC Python kernel is not running.")
            authority = _CellAuthority(
                dispatcher=self._dispatcher,
                allowed_tools=self.allowed_tools,
                max_tool_calls=self.max_tool_calls,
                ctx=contextvars.copy_context(),
            )
            with self._authority_lock:
                self._active_authority = authority
            try:
                cell_id = secrets.token_hex(6)
                req = json.dumps({"id": cell_id, "code": code, "cwd": cwd or self.cwd}, ensure_ascii=False) + "\n"
                assert self._proc.stdin is not None and self._proc.stdout is not None
                self._proc.stdin.write(req.encode("utf-8"))
                self._proc.stdin.flush()
                reply = self._read_framed_reply(timeout=timeout)
            finally:
                authority.retire()
                with self._authority_lock:
                    if self._active_authority is authority:
                        self._active_authority = None

            stdout, spill = truncate_and_spill(
                str(reply.get("stdout") or ""), limit=MAX_STDOUT_CHARS, spill_dir=self._tmpdir / "spills"
            )
            stderr = redact(str(reply.get("stderr") or ""))[:MAX_STDERR_CHARS]
            error = redact(str(reply.get("error") or ""))[:MAX_STDERR_CHARS]
            return CellResult(
                ok=bool(reply.get("ok")),
                stdout=stdout,
                stderr=stderr,
                error=error,
                tool_calls_used=authority.calls_used,
                stale_modules=tuple(reply.get("stale_modules") or ()),
                stdout_spill_path=spill,
            )

    def _read_framed_reply(self, *, timeout: float) -> dict[str, Any]:
        marker = f"{self._sentinel} ".encode("utf-8")
        result_box: list[dict[str, Any] | BaseException] = []

        def _reader() -> None:
            try:
                assert self._proc.stdout is not None
                while True:
                    line = self._proc.stdout.readline()
                    if not line:
                        raise RuntimeError("PTC kernel exited before replying.")
                    if line.startswith(marker):
                        length = int(line[len(marker):].strip())
                        body = self._proc.stdout.read(length)
                        result_box.append(json.loads(body.decode("utf-8")))
                        return
            except BaseException as exc:
                result_box.append(exc)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            self.close()
            raise TimeoutError(f"PTC kernel cell exceeded timeout ({timeout}s)")
        item = result_box[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._authority_lock:
            if self._active_authority is not None:
                self._active_authority.retire()
                self._active_authority = None
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.write(b'{"cmd":"shutdown"}\n')
                self._proc.stdin.flush()
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            if self._job_handle:
                terminate_and_close_windows_job(self._job_handle)
                self._job_handle = 0
            self._proc.kill()
            self._proc.wait(timeout=5.0)
        if self._job_handle:
            terminate_and_close_windows_job(self._job_handle)
            self._job_handle = 0
        for pipe in (self._proc.stdout, self._proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        try:
            self._rpc_sock.close()
        except OSError:
            pass
        close_windows_handle(self._parent_handle)
        self._parent_handle = 0
        shutil.rmtree(self._tmpdir, ignore_errors=True)


__all__ = ["CellResult", "DEFAULT_MAX_TOOL_CALLS", "PersistentCodeKernel"]
