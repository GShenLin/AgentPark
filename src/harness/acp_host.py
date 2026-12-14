"""Workspace-bounded ACP v1 client host capabilities: fs/* and terminal/*."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import threading
import time
import uuid

from src.file_transaction import atomic_write_text
from src.runtime_cancellation import raise_if_cancel_requested
from .process import stop_process

DEFAULT_OUTPUT_BYTE_LIMIT = 512 * 1024
MIN_OUTPUT_BYTE_LIMIT = 4 * 1024
MAX_OUTPUT_BYTE_LIMIT = 4 * 1024 * 1024


class AcpClientRpcError(RuntimeError):
    """JSON-RPC error returned to an ACP agent for a client reverse-RPC call."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)


@dataclass
class _TerminalProcess:
    terminal_id: str
    process: subprocess.Popen[bytes]
    output_limit: int
    lock: threading.Lock = field(default_factory=threading.Lock)
    buffer: bytearray = field(default_factory=bytearray)
    truncated: bool = False
    reader: threading.Thread | None = None

    def append_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self.lock:
            self.buffer.extend(chunk)
            if len(self.buffer) > self.output_limit:
                overflow = len(self.buffer) - self.output_limit
                del self.buffer[:overflow]
                self.truncated = True
                # Advance past continuation bytes so decoded output stays valid UTF-8.
                while self.buffer and (self.buffer[0] & 0xC0) == 0x80:
                    del self.buffer[0]

    def snapshot_output(self) -> tuple[str, bool]:
        with self.lock:
            text = bytes(self.buffer).decode("utf-8", errors="replace")
            return text, self.truncated

    def exit_status(self) -> dict | None:
        code = self.process.poll()
        if code is None:
            return None
        return {"exitCode": int(code), "signal": None}


class AcpHostCapabilities:
    """Serve ACP v1 client filesystem and terminal requests within workspace_root."""

    def __init__(self, workspace_root: str | Path, *, cancel_source: object = None):
        self.workspace_root = Path(workspace_root).resolve()
        self.cancel_source = cancel_source
        self.on_poll = None
        self._lock = threading.Lock()
        self._terminals: dict[str, _TerminalProcess] = {}

    @staticmethod
    def capabilities() -> dict:
        return {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True}

    def _resolve_workspace_path(self, raw_path: object) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise AcpClientRpcError(-32602, "ACP path must be a non-empty string.")
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            raise AcpClientRpcError(-32602, f"ACP path must be absolute: {raw_path}")
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.workspace_root):
            raise AcpClientRpcError(-32602, f"Path outside workspace: {raw_path}")
        return resolved

    def handle_request(self, method: str, params: dict) -> dict:
        if not isinstance(params, dict):
            raise AcpClientRpcError(-32602, f"ACP {method} requires object params.")
        handlers = {
            "fs/read_text_file": self._read_text_file,
            "fs/write_text_file": self._write_text_file,
            "terminal/create": self._terminal_create,
            "terminal/output": self._terminal_output,
            "terminal/wait_for_exit": self._terminal_wait_for_exit,
            "terminal/kill": self._terminal_kill,
            "terminal/release": self._terminal_release,
        }
        handler = handlers.get(method)
        if handler is None:
            raise AcpClientRpcError(-32601, f"Client method not supported: {method}")
        return handler(params)

    def _read_text_file(self, params: dict) -> dict:
        target = self._resolve_workspace_path(params.get("path"))
        if not target.exists():
            raise AcpClientRpcError(-32002, f"File not found: {target}")
        if not target.is_file():
            raise AcpClientRpcError(-32602, f"Not a regular file: {target}")
        line = params.get("line")
        limit = params.get("limit")
        if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
            raise AcpClientRpcError(-32602, "line must be an integer >= 1.")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise AcpClientRpcError(-32602, "limit must be an integer >= 1.")
        try:
            content = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AcpClientRpcError(-32002, f"Cannot read text file {target}: {exc}") from exc
        if line is not None or limit is not None:
            lines = content.splitlines(keepends=True)
            start = (line - 1) if line is not None else 0
            end = (start + limit) if limit is not None else len(lines)
            content = "".join(lines[start:end])
        return {"content": content}

    def _write_text_file(self, params: dict) -> dict:
        target = self._resolve_workspace_path(params.get("path"))
        content = params.get("content")
        if not isinstance(content, str):
            raise AcpClientRpcError(-32602, "fs/write_text_file requires string content.")
        if target.exists() and target.is_dir():
            raise AcpClientRpcError(-32602, f"Cannot overwrite directory: {target}")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(str(target), content, encoding="utf-8")
        except OSError as exc:
            raise AcpClientRpcError(-32000, f"Failed to write file {target}: {exc}") from exc
        return {}

    def _get_terminal(self, params: dict) -> _TerminalProcess:
        terminal_id = params.get("terminalId")
        if not isinstance(terminal_id, str) or not terminal_id:
            raise AcpClientRpcError(-32602, "terminalId must be a non-empty string.")
        with self._lock:
            term = self._terminals.get(terminal_id)
        if term is None:
            raise AcpClientRpcError(-32002, f"Unknown terminalId: {terminal_id}")
        return term

    def _terminal_create(self, params: dict) -> dict:
        command = params.get("command")
        if not isinstance(command, str) or not command.strip():
            raise AcpClientRpcError(-32602, "terminal/create requires a non-empty command string.")
        args = params.get("args")
        if args is None:
            args_list: list[str] = []
        elif isinstance(args, list) and all(isinstance(item, str) for item in args):
            args_list = list(args)
        else:
            raise AcpClientRpcError(-32602, "terminal/create args must be an array of strings.")

        raw_cwd = params.get("cwd")
        cwd = str(self._resolve_workspace_path(raw_cwd)) if raw_cwd is not None else str(self.workspace_root)
        if not os.path.isdir(cwd):
            raise AcpClientRpcError(-32602, f"Terminal cwd does not exist: {cwd}")

        env = os.environ.copy()
        raw_env = params.get("env")
        if raw_env is not None:
            if not isinstance(raw_env, list):
                raise AcpClientRpcError(-32602, "terminal/create env must be an array of {name, value}.")
            for item in raw_env:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("value"), str):
                    raise AcpClientRpcError(-32602, "Invalid env entry in terminal/create.")
                env[item["name"]] = item["value"]

        raw_limit = params.get("outputByteLimit")
        if raw_limit is None:
            output_limit = DEFAULT_OUTPUT_BYTE_LIMIT
        elif isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0:
            output_limit = max(MIN_OUTPUT_BYTE_LIMIT, min(MAX_OUTPUT_BYTE_LIMIT, raw_limit))
        else:
            raise AcpClientRpcError(-32602, "outputByteLimit must be a positive integer.")

        try:
            process = subprocess.Popen(
                [command, *args_list],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            raise AcpClientRpcError(-32000, f"Failed to start terminal command {command!r}: {exc}") from exc

        tid = uuid.uuid4().hex
        term = _TerminalProcess(terminal_id=tid, process=process, output_limit=output_limit)

        def _read() -> None:
            assert process.stdout is not None
            try:
                while True:
                    chunk = process.stdout.read(4096)
                    if not chunk:
                        break
                    term.append_bytes(chunk)
            finally:
                try:
                    process.stdout.close()
                except OSError:
                    pass

        reader = threading.Thread(target=_read, daemon=True)
        term.reader = reader
        with self._lock:
            self._terminals[tid] = term
        reader.start()
        return {"terminalId": tid}

    def _terminal_output(self, params: dict) -> dict:
        term = self._get_terminal(params)
        output, truncated = term.snapshot_output()
        payload: dict = {"output": output, "truncated": truncated}
        exit_status = term.exit_status()
        if exit_status is not None:
            payload["exitStatus"] = exit_status
        return payload

    def _terminal_wait_for_exit(self, params: dict) -> dict:
        term = self._get_terminal(params)
        ticks = 0
        while term.process.poll() is None:
            raise_if_cancel_requested(self.cancel_source)
            on_poll = self.on_poll
            if on_poll is not None and ticks % 2 == 0 and on_poll():
                self._terminate_term(term)
                break
            ticks += 1
            time.sleep(0.05)
        if term.reader is not None:
            term.reader.join(timeout=2)
        return term.exit_status() or {"exitCode": 0, "signal": None}

    @staticmethod
    def _terminate_term(term: _TerminalProcess) -> None:
        if term.process.poll() is None:
            try:
                term.process.terminate()
                term.process.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                stop_process(term.process)
        if term.reader is not None:
            term.reader.join(timeout=1.0)

    def _terminal_kill(self, params: dict) -> dict:
        term = self._get_terminal(params)
        self._terminate_term(term)
        return {}

    def _terminal_release(self, params: dict) -> dict:
        terminal_id = params.get("terminalId")
        if not isinstance(terminal_id, str) or not terminal_id:
            raise AcpClientRpcError(-32602, "terminalId must be a non-empty string.")
        with self._lock:
            term = self._terminals.pop(terminal_id, None)
        if term is None:
            raise AcpClientRpcError(-32002, f"Unknown terminalId: {terminal_id}")
        self._terminate_term(term)
        return {}

    def close(self) -> None:
        with self._lock:
            terminals = list(self._terminals.values())
            self._terminals.clear()
        for term in terminals:
            try:
                self._terminate_term(term)
            except Exception:
                pass
