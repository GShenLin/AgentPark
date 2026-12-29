from __future__ import annotations

# Codex app-server subprocess and JSON-RPC client.
import json
import queue
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from src.harness.codex_executable import resolve_executable
from .catalog_notifications import NotificationObserverRegistry, list_plugins_paginated
from .dynamic_tools import serialize_app_server_message
from .server_process import ServerProcess
from .server_requests import CodexServerRequestHandlers, ServerRequestRouter
from .thread_params import (
    CodexThreadStartResult, build_thread_start_params, list_threads_paginated,
    parse_thread_start_result, read_thread_snapshot,
)
from .active_turn import reattach_active_turn, run_active_turn

class CodexAppServerError(RuntimeError):
    def __init__(self, message: str, *, rpc_error: dict | None = None):
        super().__init__(message)
        self.rpc_error = rpc_error


class CodexAppServerClient:
    def __init__(
        self,
        command: str = "codex",
        *,
        server_request_handlers: CodexServerRequestHandlers | None = None,
    ) -> None:
        executable = resolve_executable(command)
        self.command = executable.path
        self._write_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, queue.Queue] = {}
        self._notifications: queue.Queue = queue.Queue()
        self._stderr_lines: list[str] = []
        self._closed = False
        self._stdout_closed = False
        self._stdout_error = ""
        self._close_lock = threading.Lock()
        self._generation = 1
        self._replied_requests: set[tuple[int, int]] = set()
        self._request_router = ServerRequestRouter(server_request_handlers)
        self._notification_observers = NotificationObserverRegistry()
        self.last_thread_start: CodexThreadStartResult | None = None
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
                    "clientInfo": {"name": "agentpark", "title": "AgentPark Codex Node", "version": "0.1.0"},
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

    def subscribe_notifications(
        self,
        callback: Callable[[str, dict[str, Any]], None],
        *,
        methods: Iterable[str] | None = None,
    ) -> Callable[[], None]:
        if not hasattr(self, "_notification_observers") or self._notification_observers is None:
            self._notification_observers = NotificationObserverRegistry()
        return self._notification_observers.subscribe(callback, methods=methods)

    def set_server_request_handlers(self, handlers: CodexServerRequestHandlers | None) -> None:
        self._request_router.set_handlers(handlers)

    def set_active_turn(self, thread_id: str | None, turn_ids: set[str] | frozenset[str] | None = None) -> None:
        self._request_router.set_active_turn(thread_id, turn_ids)

    def clear_active_turn(self) -> None:
        self._request_router.clear_active_turn()

    def cancel_dynamic_tool_call(self, call_id: str) -> None:
        self._request_router.cancel_tool_call(call_id)

    def cancel_all_dynamic_tool_calls(self) -> None:
        self._request_router.cancel_all_tool_calls()

    def start_thread_with_result(
        self, *, model: str, model_provider: str, provider_config: dict[str, Any], cwd: str, sandbox: str,
        base_instructions: str = "", developer_instructions: str = "", reasoning_effort: str = "",
        reasoning_summary: str = "", web_search: str = "disabled", approval_policy: str = "never",
        approvals_reviewer: str = "", service_tier: str = "", resume_thread_id: str = "",
        mcp_servers: dict[str, Any] | None = None, disable_implicit_project_trust: bool = False,
        isolated_dynamic_tools: bool = False, dynamic_tools: list[dict[str, Any]] | None = None,
        ephemeral: bool | None = None,
    ) -> CodexThreadStartResult:
        method, params = build_thread_start_params(
            model=model, model_provider=model_provider, provider_config=provider_config,
            cwd=cwd, sandbox=sandbox, base_instructions=base_instructions,
            developer_instructions=developer_instructions, reasoning_effort=reasoning_effort,
            reasoning_summary=reasoning_summary, web_search=web_search,
            approval_policy=approval_policy, approvals_reviewer=approvals_reviewer,
            service_tier=service_tier, resume_thread_id=resume_thread_id, mcp_servers=mcp_servers,
            disable_implicit_project_trust=disable_implicit_project_trust,
            isolated_dynamic_tools=isolated_dynamic_tools, dynamic_tools=dynamic_tools, ephemeral=ephemeral,
        )
        result = self.request(method, params, timeout=30.0)
        started = parse_thread_start_result(
            result, model=model, model_provider=model_provider, reasoning_effort=reasoning_effort,
            service_tier=service_tier, resume_thread_id=resume_thread_id,
            isolated_dynamic_tools=isolated_dynamic_tools, error_type=CodexAppServerError,
        )
        self.last_thread_start = started
        return started

    def start_thread(self, **kwargs: Any) -> str:
        return self.start_thread_with_result(**kwargs).thread_id

    def fork_thread(
        self,
        source_id: str,
        *,
        sandbox: str = "read-only",
        approval_policy: str = "never",
        exclude_turns: bool = True,
        ephemeral: bool = False,
    ) -> str:
        if not source_id:
            raise ValueError("Codex source thread id is required.")
        result = self.request("thread/fork", {
            "threadId": source_id,
            "ephemeral": bool(ephemeral),
            "excludeTurns": bool(exclude_turns),
            "sandbox": sandbox or "read-only",
            "approvalPolicy": approval_policy or "never",
        })
        thread = result.get("thread")
        thread_id = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(thread_id, str) or not thread_id.strip() or thread_id == source_id:
            raise CodexAppServerError("Codex app-server did not return a new forked thread id.")
        return thread_id

    def list_threads(self) -> list[dict[str, Any]]:
        return list_threads_paginated(self.request, error_type=CodexAppServerError)

    def list_plugins(self) -> list[dict[str, Any]]:
        return list_plugins_paginated(self.request, error_type=CodexAppServerError)

    def read_thread(self, thread_id: str) -> dict[str, Any]:
        return read_thread_snapshot(self.request, thread_id, error_type=CodexAppServerError)

    def run_turn(
        self, thread_id: str, text: str, *, event_handler: Callable[[dict[str, Any]], None] | None = None,
        cancel_source: object = None, consume_user_inputs=None, on_turn_started: Callable[[str], None] | None = None,
        turn_overrides: dict[str, Any] | None = None, on_handle_changed: Callable[[Any], None] | None = None,
    ) -> str:
        return run_active_turn(
            self, thread_id, text, error_type=CodexAppServerError, event_handler=event_handler,
            cancel_source=cancel_source, consume_user_inputs=consume_user_inputs, on_turn_started=on_turn_started,
            turn_overrides=turn_overrides, on_handle_changed=on_handle_changed,
        )

    def reattach_turn(
        self, thread_id: str, thread_snapshot: dict[str, Any], text: str = "", *,
        event_handler: Callable[[dict[str, Any]], None] | None = None, cancel_source: object = None,
        consume_user_inputs=None, on_turn_started: Callable[[str], None] | None = None,
        turn_overrides: dict[str, Any] | None = None, on_handle_changed: Callable[[Any], None] | None = None,
    ) -> str:
        return reattach_active_turn(
            self, thread_id, thread_snapshot, text=text, error_type=CodexAppServerError, event_handler=event_handler,
            cancel_source=cancel_source, consume_user_inputs=consume_user_inputs, on_turn_started=on_turn_started,
            turn_overrides=turn_overrides, on_handle_changed=on_handle_changed,
        )

    def is_alive(self) -> bool:
        return not self._closed and not self._stdout_closed and self._proc.poll() is None

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._generation += 1
        self._request_router.cancel_all_tool_calls()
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
            for raw_line in stdout:
                line = raw_line.decode("utf-8", errors="strict") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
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
                    observers = getattr(self, "_notification_observers", None)
                    if observers is not None:
                        raw_params = message.get("params")
                        observers.dispatch(message["method"], raw_params if isinstance(raw_params, dict) else {})
        except (OSError, UnicodeError) as exc:
            self._stdout_error = f"app-server stdout failed: {exc}"
            self._append_stderr(self._stdout_error)
        finally:
            self._stdout_closed = True
            self._fail_pending(f"Codex app-server output closed. {self._stderr_summary()}")

    def _read_stderr(self) -> None:
        stderr = self._proc.stderr
        if stderr is None:
            return
        try:
            for raw_line in stderr:
                line = (
                    raw_line.decode("utf-8", errors="replace")
                    if isinstance(raw_line, (bytes, bytearray))
                    else str(raw_line)
                )
                self._append_stderr(line.rstrip())
        except OSError:
            pass

    def _handle_server_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        generation = self._generation

        def on_declined(req_method: str, req_params: dict[str, Any]) -> None:
            self._notifications.put(
                {"method": "agentpark/serverRequestDeclined", "params": {"requestMethod": req_method, "request": req_params}}
            )

        def on_reply(payload: dict[str, Any]) -> None:
            with self._close_lock:
                if self._closed or generation != self._generation:
                    return
                key = (generation, int(request_id))
                if key in self._replied_requests:
                    return
                self._replied_requests.add(key)
            try:
                self._send(payload)
            except (CodexAppServerError, OSError) as exc:
                self._append_stderr(f"failed to reply to server request {method!r}: {exc}")
                self._notifications.put({
                    "method": "agentpark/serverRequestSendFailed",
                    "params": {"requestMethod": method, "requestId": request_id, "error": str(exc)},
                })

        self._request_router.dispatch(
            generation=generation, request_id=request_id, method=method,
            params=params, on_declined=on_declined, on_reply=on_reply,
        )

    def _send(self, payload: dict[str, Any]) -> None:
        stdin = self._proc.stdin
        if stdin is None or self._proc.poll() is not None:
            raise CodexAppServerError(f"Codex app-server is not running. {self._stderr_summary()}")
        try:
            encoded = serialize_app_server_message(payload)
        except ValueError as exc:
            raise CodexAppServerError(str(exc)) from exc
        with self._write_lock:
            stdin.write(encoded)
            stdin.flush()

    def _raise_if_exited(self) -> None:
        code = self._proc.poll()
        if code is not None:
            raise CodexAppServerError(f"Codex app-server exited with code {code}. {self._stderr_summary()}")
        if self._stdout_closed:
            detail = self._stdout_error or "stdout stream closed unexpectedly"
            raise CodexAppServerError(f"Codex app-server protocol stream failed ({detail}). {self._stderr_summary()}")

    def _append_stderr(self, line: str) -> None:
        if not line:
            return
        self._stderr_lines.append(line)
        if len(self._stderr_lines) > 40:
            del self._stderr_lines[:-40]

    def _stderr_summary(self) -> str:
        text = " | ".join(self._stderr_lines[-5:])
        return f"stderr: {text}" if text else "stderr is empty."


__all__ = ["CodexAppServerClient", "CodexAppServerError", "CodexThreadStartResult"]
