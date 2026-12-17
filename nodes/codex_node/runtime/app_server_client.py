from __future__ import annotations

# Codex app-server subprocess and JSON-RPC client.
import json
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from src.harness.codex_executable import resolve_executable
from .server_process import ServerProcess
from .active_turn import run_active_turn

class CodexAppServerError(RuntimeError):
    def __init__(self, message: str, *, rpc_error: dict | None = None):
        super().__init__(message)
        self.rpc_error = rpc_error


class CodexAppServerClient:
    def __init__(self, command: str = "codex") -> None:
        executable = resolve_executable(command)
        self.command = executable.path
        self._write_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, queue.Queue] = {}
        self._notifications: queue.Queue = queue.Queue()
        self._stderr_lines: list[str] = []
        self._closed = False
        self._close_lock = threading.Lock()
        try:
            self._server_process = ServerProcess(executable)
            self._proc = self._server_process.process
        except OSError as exc:
            raise CodexAppServerError(f"Failed to launch Codex app-server with {self.command!r}: {exc}") from exc
        self._stdout_thread = threading.Thread(target=self._read_stdout, name="codex-app-server-stdout", daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, name="codex-app-server-stderr", daemon=True)
        try:
            self._stdout_thread.start()
            self._stderr_thread.start()
            self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "agentpark",
                        "title": "AgentPark Codex Node",
                        "version": "0.1.0",
                    },
                    "capabilities": {"experimentalApi": True},
                },
                timeout=20.0,
            )
            self.notify("initialized", {})
        except BaseException:
            self.close()
            raise

    def request(self, method: str, params: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        if self._closed:
            raise CodexAppServerError("Codex app-server client is closed.")
        with self._request_lock:
            request_id = self._next_id
            self._next_id += 1
            response_queue: queue.Queue = queue.Queue(maxsize=1)
            self._pending[request_id] = response_queue
        try:
            self._send({"method": method, "id": request_id, "params": params})
            deadline = time.monotonic() + max(0.1, timeout)
            while True:
                try:
                    response = response_queue.get(timeout=0.1)
                    break
                except queue.Empty as exc:
                    self._raise_if_exited()
                    if time.monotonic() >= deadline:
                        raise CodexAppServerError(
                            f"Codex app-server request {method!r} timed out. {self._stderr_summary()}"
                        ) from exc
        finally:
            with self._request_lock:
                self._pending.pop(request_id, None)
        if not isinstance(response, dict):
            raise CodexAppServerError(f"Codex app-server returned an invalid response for {method!r}.")
        if "error" in response:
            raise CodexAppServerError(f"Codex app-server {method!r} failed: {response['error']}",
                                      rpc_error=response["error"])
        result = response.get("result")
        if not isinstance(result, dict):
            raise CodexAppServerError(f"Codex app-server {method!r} response has no result object.")
        return result

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"method": method, "params": params})

    def start_thread(
        self,
        *,
        model: str,
        model_provider: str,
        provider_config: dict[str, Any],
        cwd: str,
        sandbox: str,
        base_instructions: str = "",
        developer_instructions: str = "",
        reasoning_effort: str = "",
        web_search: str = "disabled",
        resume_thread_id: str = "",
        mcp_servers: dict[str, Any] | None = None,
    ) -> str:
        config_overrides: dict[str, Any] = {f"model_providers.{model_provider}": provider_config}
        if reasoning_effort:
            config_overrides["model_reasoning_effort"] = reasoning_effort
        config_overrides["web_search"] = web_search
        if mcp_servers:
            for server_name, server_cfg in mcp_servers.items():
                config_overrides[f"mcp_servers.{server_name}"] = server_cfg
        params: dict[str, Any] = {
            "model": model,
            "modelProvider": model_provider,
            "cwd": cwd,
            "approvalPolicy": "never",
            "sandbox": sandbox,
            "config": config_overrides,
        }
        if not resume_thread_id:
            params["experimentalRawEvents"] = True
        if base_instructions:
            params["baseInstructions"] = base_instructions
        if developer_instructions:
            params["developerInstructions"] = developer_instructions
        if resume_thread_id:
            params["threadId"] = resume_thread_id
            result = self.request("thread/resume", params, timeout=30.0)
        else:
            result = self.request("thread/start", params, timeout=30.0)
        thread = result.get("thread")
        thread_id = str(thread.get("id") or "").strip() if isinstance(thread, dict) else ""
        if not thread_id:
            raise CodexAppServerError("Codex app-server did not return a thread id.")
        return thread_id

    def fork_thread(self, source_id: str) -> str:
        if not source_id:
            raise ValueError("Codex source thread id is required.")
        result = self.request("thread/fork", {
            "threadId": source_id, "ephemeral": False, "excludeTurns": True,
            "sandbox": "read-only", "approvalPolicy": "never",
        })
        thread = result.get("thread")
        thread_id = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(thread_id, str) or not thread_id.strip() or thread_id == source_id:
            raise CodexAppServerError("Codex app-server did not return a new forked thread id.")
        return thread_id

    def list_threads(self) -> list[dict[str, Any]]:
        threads: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, Any] = {
                "limit": 100,
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "modelProviders": [],
            }
            if cursor:
                params["cursor"] = cursor
            result = self.request("thread/list", params, timeout=30.0)
            data = result.get("data")
            if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                raise CodexAppServerError("Codex app-server thread/list returned invalid thread data.")
            threads.extend(dict(item) for item in data)
            next_cursor = str(result.get("nextCursor") or "").strip()
            if not next_cursor:
                return threads
            if next_cursor in seen_cursors:
                raise CodexAppServerError("Codex app-server thread/list returned a repeated pagination cursor.")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def read_thread(self, thread_id: str) -> dict[str, Any]:
        selected_thread_id = str(thread_id or "").strip()
        if not selected_thread_id:
            raise ValueError("Codex thread id is required.")
        result = self.request(
            "thread/read",
            {"threadId": selected_thread_id, "includeTurns": True},
            timeout=30.0,
        )
        thread = result.get("thread")
        if not isinstance(thread, dict):
            raise CodexAppServerError("Codex app-server thread/read returned no thread.")
        returned_thread_id = str(thread.get("id") or "").strip()
        if returned_thread_id != selected_thread_id:
            raise CodexAppServerError(
                f"Codex app-server thread/read returned thread {returned_thread_id!r}, expected {selected_thread_id!r}."
            )
        return dict(thread)

    def run_turn(
        self,
        thread_id: str,
        text: str,
        *,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
        cancel_source: object = None,
        consume_user_inputs=None,
    ) -> str:
        return run_active_turn(self, thread_id, text, error_type=CodexAppServerError,
            event_handler=event_handler, cancel_source=cancel_source, consume_user_inputs=consume_user_inputs)

    def is_alive(self) -> bool:
        return not self._closed and self._proc.poll() is None

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._server_process.close()
            self._fail_pending("Codex app-server closed.")
            for worker in (self._stdout_thread, self._stderr_thread):
                if worker.ident is None:
                    continue
                worker.join(timeout=5)
                if worker.is_alive():
                    raise CodexAppServerError("Codex reader did not exit after its process tree stopped.")
            for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if pipe is not None:
                    pipe.close()
            self._closed = True

    def _fail_pending(self, message: str) -> None:
        with self._request_lock:
            for pending in self._pending.values():
                try:
                    pending.put_nowait({"error": message})
                except queue.Full:
                    pass  # A response already won the race with shutdown.

    def _read_stdout(self) -> None:
        stdout = self._proc.stdout
        if stdout is None:
            return
        try:
            for line in stdout:
                text = line.strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except json.JSONDecodeError:
                    self._append_stderr(f"invalid app-server JSON: {text}")
                    continue
                if not isinstance(message, dict):
                    continue
                request_id = message.get("id")
                if isinstance(request_id, int) and ("result" in message or "error" in message):
                    with self._request_lock:
                        pending = self._pending.get(request_id)
                    if pending is not None:
                        try:
                            pending.put_nowait(message)
                        except queue.Full:
                            pass
                    continue
                if isinstance(request_id, int) and isinstance(message.get("method"), str):
                    self._handle_server_request(message)
                    continue
                if isinstance(message.get("method"), str):
                    self._notifications.put(message)
        except (OSError, UnicodeError) as exc:
            self._append_stderr(f"app-server stdout failed: {exc}")
        finally:
            self._fail_pending(f"Codex app-server output closed. {self._stderr_summary()}")

    def _read_stderr(self) -> None:
        stderr = self._proc.stderr
        if stderr is None:
            return
        for line in stderr:
            self._append_stderr(line.rstrip())

    def _handle_server_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = str(message.get("method") or "")
        self._notifications.put(
            {
                "method": "agentpark/serverRequestDeclined",
                "params": {"requestMethod": method, "request": message.get("params")},
            }
        )
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            self._send({"id": request_id, "result": {"decision": "decline"}})
            return
        if method == "item/permissions/requestApproval":
            self._send({"id": request_id, "result": {"permissions": {}, "scope": "turn"}})
            return
        if method == "mcpServer/elicitation/request":
            self._send({"id": request_id, "result": {"action": "decline", "content": None, "_meta": None}})
            return
        self._send(
            {
                "id": request_id,
                "error": {
                    "code": -32601,
                    "message": f"AgentPark Codex Node does not implement server request {method!r}.",
                },
            }
        )

    def _send(self, payload: dict[str, Any]) -> None:
        stdin = self._proc.stdin
        if stdin is None or self._proc.poll() is not None:
            raise CodexAppServerError(f"Codex app-server is not running. {self._stderr_summary()}")
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            stdin.write(line + "\n")
            stdin.flush()

    def _raise_if_exited(self) -> None:
        code = self._proc.poll()
        if code is not None:
            raise CodexAppServerError(f"Codex app-server exited with code {code}. {self._stderr_summary()}")

    def _append_stderr(self, line: str) -> None:
        if not line:
            return
        self._stderr_lines.append(line)
        if len(self._stderr_lines) > 40:
            del self._stderr_lines[:-40]

    def _stderr_summary(self) -> str:
        text = " | ".join(self._stderr_lines[-5:])
        return f"stderr: {text}" if text else "stderr is empty."


__all__ = ["CodexAppServerClient", "CodexAppServerError"]
