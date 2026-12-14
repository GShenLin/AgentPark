"""Remote-forwarded ACP v1 client host capabilities and workspace context."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import ntpath
import posixpath
import shlex
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from src.remote_workspace.client import execute_remote_request
from src.remote_workspace.inspection import WorkspaceInspection
from src.runtime_cancellation import raise_if_cancel_requested
from .acp_host import (
    AcpClientRpcError,
    DEFAULT_OUTPUT_BYTE_LIMIT,
    MAX_OUTPUT_BYTE_LIMIT,
    MIN_OUTPUT_BYTE_LIMIT,
)


def _uses_windows_paths(path: str) -> bool:
    return ntpath.isabs(path) and (len(path) >= 2 and path[1] == ":" or path.startswith("\\\\"))


def _normalize_remote_path(raw_path: object, workspace_root: str) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AcpClientRpcError(-32602, "ACP path must be a non-empty string.")
    text = raw_path.strip()
    win = _uses_windows_paths(workspace_root)
    mod = ntpath if win else posixpath
    if not mod.isabs(text):
        raise AcpClientRpcError(-32602, f"ACP path must be absolute: {raw_path}")
    root_norm = mod.normpath(workspace_root)
    cand_norm = mod.normpath(text)
    if win:
        root_cmp = root_norm.lower()
        cand_cmp = cand_norm.lower()
        root_drive, _ = ntpath.splitdrive(root_cmp)
        cand_drive, _ = ntpath.splitdrive(cand_cmp)
        if root_drive != cand_drive:
            raise AcpClientRpcError(-32602, f"Path outside workspace: {raw_path}")
        if cand_cmp != root_cmp and not cand_cmp.startswith(root_cmp.rstrip("\\") + "\\"):
            raise AcpClientRpcError(-32602, f"Path outside workspace: {raw_path}")
    else:
        root_prefix = "/" if root_norm == "/" else root_norm.rstrip("/") + "/"
        if cand_norm != root_norm and not cand_norm.startswith(root_prefix):
            raise AcpClientRpcError(-32602, f"Path outside workspace: {raw_path}")
    return cand_norm


def _format_remote_command(command: str, args: list[str], *, windows: bool) -> str:
    if not args:
        return command
    if windows:
        return subprocess.list2cmdline([command, *args])
    return shlex.join([command, *args])


def _truncate_output(text: str, output_limit: int) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= output_limit:
        return text, False
    sliced = bytearray(raw[-output_limit:])
    while sliced and (sliced[0] & 0xC0) == 0x80:
        del sliced[0]
    return bytes(sliced).decode("utf-8", errors="replace"), True


@dataclass
class _RemoteTerminal:
    terminal_id: str
    output_limit: int
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    output: str = ""
    truncated: bool = False
    exit_code: int | None = None
    thread: threading.Thread | None = None

    def finish(self, output: str, exit_code: int) -> None:
        trimmed, truncated = _truncate_output(output, self.output_limit)
        with self.lock:
            self.output = trimmed
            self.truncated = truncated
            self.exit_code = int(exit_code)
        self.done.set()

    def snapshot(self) -> tuple[str, bool, dict | None]:
        with self.lock:
            exit_status = None if self.exit_code is None else {"exitCode": self.exit_code, "signal": None}
            return self.output, self.truncated, exit_status


class RemoteAcpHostCapabilities:
    """Serve ACP v1 client fs/* and terminal/* callbacks by forwarding to a remote worker."""

    def __init__(
        self,
        worker_id: str,
        remote_working_path: str,
        *,
        cancel_source: object = None,
        remote_platform: str = "",
        executor: Callable[..., Any] | None = None,
    ) -> None:
        self.worker_id = str(worker_id or "").strip()
        self.remote_working_path = str(remote_working_path or "").strip()
        self.cancel_source = cancel_source
        self.remote_platform = str(remote_platform or "").strip().lower()
        self._executor = executor or execute_remote_request
        self.on_poll = None
        self._lock = threading.Lock()
        self._terminals: dict[str, _RemoteTerminal] = {}

    @staticmethod
    def capabilities() -> dict:
        return {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True}

    def _is_windows(self) -> bool:
        if self.remote_platform:
            return self.remote_platform == "windows"
        return _uses_windows_paths(self.remote_working_path)

    def _run_remote(self, tool_name: str, arguments: dict[str, Any], *, working_path: str | None = None,
                    timeout_seconds: float = 30.0, cancel_source: object = None) -> dict[str, Any]:
        payload = {
            "task_id": uuid.uuid4().hex,
            "worker_id": self.worker_id,
            "tool_name": tool_name,
            "arguments": arguments,
            "working_path": working_path or self.remote_working_path,
            "timeout_seconds": timeout_seconds,
        }
        raw = self._executor(payload, cancel_source=self.cancel_source if cancel_source is None else cancel_source)
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                decoded = json.loads(raw)
                if isinstance(decoded, dict):
                    return decoded
            except json.JSONDecodeError:
                return {"status": "success", "content": raw}
        raise AcpClientRpcError(-32000, f"Remote worker returned invalid payload for {tool_name}.")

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
        target = _normalize_remote_path(params.get("path"), self.remote_working_path)
        line = params.get("line")
        limit = params.get("limit")
        if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
            raise AcpClientRpcError(-32602, "line must be an integer >= 1.")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise AcpClientRpcError(-32602, "limit must be an integer >= 1.")
        args: dict[str, Any] = {"file_path": target}
        if line is not None:
            args["start_line"] = line
        if limit is not None:
            args["end_line"] = (line or 1) + limit - 1
        try:
            data = self._run_remote("read_file", args)
        except Exception as exc:
            raise AcpClientRpcError(-32002, f"Remote read failed for {target}: {exc}") from exc
        if data.get("status") == "error":
            raise AcpClientRpcError(-32002, str(data.get("error") or f"Cannot read remote file: {target}"))
        return {"content": str(data.get("content") or "")}

    def _write_text_file(self, params: dict) -> dict:
        target = _normalize_remote_path(params.get("path"), self.remote_working_path)
        content = params.get("content")
        if not isinstance(content, str):
            raise AcpClientRpcError(-32602, "fs/write_text_file requires string content.")
        try:
            data = self._run_remote("write_file", {"file_path": target, "content": content})
        except Exception as exc:
            raise AcpClientRpcError(-32000, f"Remote write failed for {target}: {exc}") from exc
        if data.get("status") == "error":
            raise AcpClientRpcError(-32000, str(data.get("error") or f"Cannot write remote file: {target}"))
        return {}

    def _get_terminal(self, params: dict) -> _RemoteTerminal:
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
        cwd = _normalize_remote_path(raw_cwd, self.remote_working_path) if raw_cwd is not None else self.remote_working_path
        raw_limit = params.get("outputByteLimit")
        if raw_limit is None:
            output_limit = DEFAULT_OUTPUT_BYTE_LIMIT
        elif isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0:
            output_limit = max(MIN_OUTPUT_BYTE_LIMIT, min(MAX_OUTPUT_BYTE_LIMIT, raw_limit))
        else:
            raise AcpClientRpcError(-32602, "outputByteLimit must be a positive integer.")

        command_line = _format_remote_command(command.strip(), args_list, windows=self._is_windows())
        tid = uuid.uuid4().hex
        term = _RemoteTerminal(terminal_id=tid, output_limit=output_limit)

        def _worker() -> None:
            try:
                data = self._run_remote(
                    "execute_console_command",
                    {"command": command_line},
                    working_path=cwd,
                    timeout_seconds=30.0,
                    cancel_source=term.cancel_event,
                )
                stdout = str(data.get("stdout") or "")
                stderr = str(data.get("stderr") or "")
                combined = f"{stdout}\n{stderr}".strip() if stdout and stderr else (stdout or stderr)
                if not combined and data.get("error"):
                    combined = str(data["error"])
                code = data.get("returncode")
                if not isinstance(code, int):
                    code = 0 if data.get("status") == "success" else 1
                term.finish(combined, code)
            except Exception as exc:
                term.finish(f"Remote terminal error: {exc}", 1)

        thread = threading.Thread(target=_worker, name=f"acp-remote-term-{tid[:8]}", daemon=True)
        term.thread = thread
        with self._lock:
            self._terminals[tid] = term
        thread.start()
        return {"terminalId": tid}

    def _terminal_output(self, params: dict) -> dict:
        term = self._get_terminal(params)
        output, truncated, exit_status = term.snapshot()
        payload: dict[str, Any] = {"output": output, "truncated": truncated}
        if exit_status is not None:
            payload["exitStatus"] = exit_status
        return payload

    def _terminal_wait_for_exit(self, params: dict) -> dict:
        term = self._get_terminal(params)
        ticks = 0
        while not term.done.is_set():
            try:
                raise_if_cancel_requested(self.cancel_source)
            except BaseException:
                term.cancel_event.set()
                raise
            on_poll = self.on_poll
            if on_poll is not None and ticks % 2 == 0 and on_poll():
                term.cancel_event.set()
                break
            ticks += 1
            time.sleep(0.05)
        if term.thread is not None:
            term.thread.join(timeout=2.0)
        _, _, exit_status = term.snapshot()
        return exit_status or {"exitCode": 1, "signal": None}

    def _terminal_kill(self, params: dict) -> dict:
        term = self._get_terminal(params)
        term.cancel_event.set()
        if term.thread is not None:
            term.thread.join(timeout=2.0)
        return {}

    def _terminal_release(self, params: dict) -> dict:
        terminal_id = params.get("terminalId")
        if not isinstance(terminal_id, str) or not terminal_id:
            raise AcpClientRpcError(-32602, "terminalId must be a non-empty string.")
        with self._lock:
            term = self._terminals.pop(terminal_id, None)
        if term is None:
            raise AcpClientRpcError(-32002, f"Unknown terminalId: {terminal_id}")
        term.cancel_event.set()
        if term.thread is not None:
            term.thread.join(timeout=2.0)
        return {}

    def close(self) -> None:
        with self._lock:
            terminals = list(self._terminals.values())
            self._terminals.clear()
        for term in terminals:
            term.cancel_event.set()
        for term in terminals:
            if term.thread is not None:
                term.thread.join(timeout=1.0)


def inspect_remote_acp_workspace(
    worker_id: str,
    remote_working_path: str,
    *,
    cancel_source: object = None,
    executor: Callable[..., Any] | None = None,
) -> WorkspaceInspection | None:
    """Verify remote workspace reachability and return host inspection when supported."""
    run = executor or execute_remote_request
    try:
        raw = run(
            {
                "task_id": uuid.uuid4().hex,
                "worker_id": worker_id,
                "tool_name": "inspect_workspace",
                "arguments": {},
                "working_path": remote_working_path,
                "timeout_seconds": 20.0,
            },
            cancel_source=cancel_source,
        )
    except Exception as exc:
        if "does not support tool: inspect_workspace" in str(exc):
            # Older worker without inspect_workspace: verify directory existence via list_directories.
            run(
                {
                    "task_id": uuid.uuid4().hex,
                    "worker_id": worker_id,
                    "tool_name": "list_directories",
                    "arguments": {"path": remote_working_path},
                    "working_path": remote_working_path,
                    "timeout_seconds": 15.0,
                },
                cancel_source=cancel_source,
            )
            return None
        raise
    if not isinstance(raw, str):
        raise ValueError("Remote worker returned an invalid workspace inspection response.")
    return WorkspaceInspection.model_validate_json(raw)


def build_remote_acp_directive(
    remote_working_path: str,
    inspection: WorkspaceInspection | None = None,
) -> str:
    """Build explicit instructions directing a local ACP CLI to operate on the bound remote workspace."""
    lines = [
        "[Remote Workspace Mode]",
        "This ACP session is bound to a remote execution device.",
        f"- Remote working directory: {remote_working_path}",
    ]
    if inspection is not None:
        lines.append(f"- Remote platform: {inspection.platform}")
        lines.append(f"- Remote shell: {inspection.shell}")
        lines.append(f"- Remote timezone: {inspection.timezone}")
    lines.extend([
        "Your local process working directory is an empty placeholder sandbox and does NOT contain the target project.",
        "You MUST use the `remote_workspace` MCP tools (`remote_read_file`, `remote_write_file`, `remote_apply_patch`, "
        "`remote_list_files`, `remote_search_text`, `remote_execute_command`, `remote_list_directories`, "
        "`remote_inspect_workspace`) for ALL file reads/writes, searches, and shell commands targeting this workspace.",
        "Do NOT inspect, modify, or run shell commands against the empty local placeholder directory using built-in local tools.",
    ])
    if inspection is not None and inspection.project_instructions.text.strip():
        lines.append("")
        lines.append("[Remote Project Instructions]")
        lines.append(inspection.project_instructions.text.strip())
    return "\n".join(lines)
