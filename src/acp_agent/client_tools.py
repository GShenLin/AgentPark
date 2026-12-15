"""Optional ACP client operations, gated by the Agent's live native tool registry."""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
import time

from functions.console_completion_policy import classify_console_command
from functions.console_tools import execute_console_command
from functions.file_read_tools import read_file
from functions.file_write_tools import write_file
from src.runtime_cancellation import current_tool_call_cancel_source, raise_if_cancel_requested
from src.tool.base_tool import BaseTool
from src.tool.tool_call_protocol import ToolCallEnvelope


_CALL_ID = ContextVar("acp_terminal_call_id")
_TEXT = {"type": "string"}
_LINE = {"type": "integer", "minimum": 1}
Rpc = Callable[[str, dict], dict]


def _declaration(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required,
                       "additionalProperties": False},
    }}


class ClientTools:
    def __init__(self, session_id: str, cwd: str, capabilities: dict,
                 request: Rpc, cleanup: Rpc | None, emit: Callable[[dict], None]):
        self.session_id, self.cwd = session_id, cwd
        self.request, self.cleanup, self.emit = request, cleanup, emit
        fs = capabilities.get("fs")
        if fs is None:
            fs = {}
        if not isinstance(fs, dict):
            raise ValueError("Expected an object for ACP client file capabilities.")
        # Keep a stable callback identity across transactional skill activation.
        self.offers = []
        if fs.get("readTextFile") is True:
            self.offers.append((read_file, self._read, _declaration(
                "acp_read_text_file", "Read a text file from the ACP editor including unsaved changes. "
                "Use 1-based line and a positive line count (limit) for partial reads.",
                {"path": _TEXT, "line": _LINE, "limit": _LINE}, ["path"],
            )))
        if fs.get("writeTextFile") is True:
            self.offers.append((write_file, self._write, _declaration(
                "acp_write_text_file", "Create or replace a complete text file through the ACP editor.",
                {"path": _TEXT, "content": _TEXT}, ["path", "content"],
            )))
        if capabilities.get("terminal") is True:
            if cleanup is None:
                raise ValueError("ACP terminal support requires client resource cleanup.")
            self.offers.append((execute_console_command, self._terminal, _declaration(
                "acp_run_terminal", "Run an executable with an argument array in the ACP client's terminal, "
                "in the session working directory. Returns combined output and exit status.",
                {"command": _TEXT, "args": {"type": "array", "items": _TEXT}}, ["command", "args"],
            )))

    def register(self, tools: BaseTool) -> None:
        for native, callback, declaration in self.offers:
            if tools.function_map.get(native.__name__) is native:
                tools.register_external_tool(declaration, callback)

    @staticmethod
    def bind_call(call: ToolCallEnvelope) -> None:
        if call.name == "acp_run_terminal":
            # ToolTask copies its caller's ContextVars into the execution thread.
            _CALL_ID.set(call.call_id)

    def _path(self, path: str) -> dict:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("ACP file operations require a path.")
        return {"sessionId": self.session_id, "path": str((Path(self.cwd) / path).resolve())}

    def _read(self, path: str, line: int | None = None, limit: int | None = None) -> dict:
        params = self._path(path)
        for key, value in (("line", line), ("limit", limit)):
            if value is not None:
                if type(value) is not int or value < 1:
                    raise ValueError(f"ACP {key} must be a positive integer.")
                params[key] = value
        result = self.request("fs/read_text_file", params)
        if not isinstance(result.get("content"), str):
            raise ValueError("ACP read_text_file result requires string content.")
        return {"path": params["path"], "content": result["content"]}

    def _write(self, path: str, content: str) -> dict:
        if not isinstance(content, str):
            raise ValueError("ACP write_text_file requires string content.")
        params = self._path(path)
        self.request("fs/write_text_file", {**params, "content": content})
        return {"status": "completed", "path": params["path"], "chars_written": len(content)}

    def _terminal(self, command: str, args: list[str]) -> dict:
        if (not isinstance(command, str) or not command.strip() or not isinstance(args, list)
                or any(not isinstance(arg, str) for arg in args)):
            raise ValueError("ACP terminal requires an executable and an array of string arguments.")
        profile = classify_console_command(" ".join([command, *args]))
        if profile.blocked:
            return {"status": "blocked", "error": profile.block_error, "hint": profile.hint}
        created = self.request("terminal/create", {
            "sessionId": self.session_id, "command": command, "args": args, "cwd": self.cwd,
        })
        tid = created.get("terminalId")
        if not isinstance(tid, str) or not tid:
            raise ValueError("ACP terminal/create result requires terminalId.")
        params = {"sessionId": self.session_id, "terminalId": tid}
        exited = False
        try:
            cancel = current_tool_call_cancel_source()
            raise_if_cancel_requested(cancel)
            self.emit({"sessionUpdate": "tool_call_update", "toolCallId": _CALL_ID.get(),
                       "content": [{"type": "terminal", "terminalId": tid}]})
            # Keep individual ToolTask cancellation responsive. The client may
            # serve wait_for_exit synchronously, so poll before requesting it.
            while True:
                raise_if_cancel_requested(cancel)
                output = self._output(params)
                if output.get("exitStatus") is not None:
                    break
                time.sleep(0.15)
            status = self.request("terminal/wait_for_exit", params)
            exited = True
            output = self._output(params)
            code, signal = status.get("exitCode"), status.get("signal")
            if type(code) is not int and not isinstance(signal, str):
                raise ValueError("ACP terminal exit requires a code or signal.")
            return {"status": "completed" if code == 0 and not signal else "failed",
                    "exitCode": code, "signal": signal, "output": output["output"], "truncated": output["truncated"]}
        finally:
            try:
                if not exited:
                    self.cleanup("terminal/kill", params)
            finally:
                self.cleanup("terminal/release", params)

    def _output(self, params: dict) -> dict:
        output = self.request("terminal/output", params)
        if not isinstance(output.get("output"), str) or type(output.get("truncated")) is not bool:
            raise ValueError("ACP terminal/output requires output text and a truncated flag.")
        return output
