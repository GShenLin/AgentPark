"""ACP JSON-RPC contract over an owned resident JSONL process."""
from __future__ import annotations

from collections.abc import Callable
import queue
import time

from src.runtime_cancellation import raise_if_cancel_requested
from .acp_host import AcpClientRpcError
from .jsonl_process import JsonlProcess


class AcpRemoteError(RuntimeError):
    def __init__(self, method: str, error: object):
        if not isinstance(error, dict) or type(error.get("code")) is not int or not isinstance(error.get("message"), str):
            raise ValueError(f"ACP {method} error must be a JSON-RPC error object.")
        super().__init__(f"ACP {method} failed: {error}")
        self.method = method
        self.code = error["code"]
        self.data = error.get("data")


class AcpClient(JsonlProcess):
    def allow_tool_once(self, params: dict) -> bool:
        """Unattended clients deny permission unless a scoped policy opts in."""
        return False

    def __init__(self, argv, *, on_update, on_client_request=None, on_close=None, **kwargs):
        super().__init__(argv, **kwargs)
        self.on_update = on_update
        self.on_client_request = on_client_request
        self.on_close = on_close
        self.sequence = 0
        self._primary_active = False
        self._side_requests: dict[int, tuple[str, Callable[[dict], None]]] = {}

    @property
    def primary_request_active(self) -> bool:
        return self._primary_active

    def start_side_request(self, method: str, params: dict, on_response: Callable[[dict], None]) -> int:
        if not self._primary_active:
            raise RuntimeError("Cannot start an ACP side request without an active primary request.")
        self.sequence += 1
        request_id = self.sequence
        self._side_requests[request_id] = (method, on_response)
        self._write({"id": request_id, "method": method, "params": params})
        return request_id

    def close(self):
        try:
            super().close()
        finally:
            if self.on_close is not None:
                on_close = self.on_close
                self.on_close = None
                on_close()

    def _write(self, value):
        self.send({"jsonrpc": "2.0", **value})

    def notify(self, method: str, params: dict) -> None:
        self._write({"method": method, "params": params})

    def drain_updates(self, *, timeout: float = 0.0, stop_when: Callable[[], bool] | None = None) -> None:
        """Consume asynchronous session/update notifications outside an active request."""
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot drain ACP updates while a request is still pending.")
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if stop_when is not None and stop_when():
                return
            raise_if_cancel_requested(self.cancel_source)
            remaining = deadline - time.monotonic()
            try:
                if remaining > 0:
                    value = self.inbox.get(timeout=min(0.05, remaining))
                else:
                    value = self.inbox.get_nowait()
            except queue.Empty:
                if self.closed.is_set() or remaining <= 0:
                    return
                continue
            if value is None:
                self.inbox.put_nowait(None)
                return
            if isinstance(value, Exception):
                raise value
            if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
                raise ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
            if value.get("method") == "session/update" and "id" not in value:
                update_params = value.get("params")
                if not isinstance(update_params, dict):
                    raise ValueError("ACP session/update requires params.")
                self.on_update(update_params)
            elif "method" in value and "id" in value:
                self._write({"id": value["id"], "error": {"code": -32601, "message": "Client method not supported"}})

    def request(self, method: str, params: dict, *, on_poll=None, on_permission=None) -> dict:
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot start an ACP request while another request is still pending.")
        session = params.get('sessionId')
        self.sequence += 1
        request_id = self.sequence
        self._primary_active = True
        primary_result: dict | None = None
        try:
            self._write({"id": request_id, "method": method, "params": params})
            while primary_result is None or self._side_requests:
                message = self.receive(on_poll=on_poll if primary_result is None else None)
                if message.get("jsonrpc") != "2.0":
                    raise ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
                if "method" in message:
                    if message["method"] == "session/update" and "id" not in message:
                        update_params = message.get("params")
                        if not isinstance(update_params, dict):
                            raise ValueError("ACP session/update requires params.")
                        self.on_update(update_params)
                    elif "id" in message:
                        if message["method"] == "session/request_permission":
                            perm_params = message.get("params")
                            if on_permission is not None:
                                if (primary_result is not None or method != 'session/prompt' or not session
                                        or not isinstance(perm_params, dict)
                                        or perm_params.get('sessionId') != session):
                                    raise ValueError('Unexpected ACP permission request outside the active session.')
                                from .acp_permission import permission_outcome
                                outcome = permission_outcome(perm_params, on_permission)
                                self._write({'id': message['id'], 'result': {'outcome': outcome}})
                                continue
                            if isinstance(perm_params, dict) and self.allow_tool_once(perm_params):
                                options = [o for o in perm_params["options"] if o["kind"] == "allow_once"]
                                if len(options) != 1 or not isinstance(options[0]["optionId"], str) or not options[0]["optionId"]:
                                    raise ValueError("ACP requires one explicit allow_once option.")
                                self._write({"id": message["id"], "result": {"outcome": {
                                    "outcome": "selected", "optionId": options[0]["optionId"]}}})
                                continue
                            self._write({"id": message["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                            raise RuntimeError("ACP runtime requested interactive permission; this node supports unattended execution only.")
                        if self.on_client_request is not None:
                            client_params = message.get("params")
                            if client_params is not None and not isinstance(client_params, dict):
                                self._write({"id": message["id"], "error": {"code": -32602, "message": "Params must be an object"}})
                                continue
                            try:
                                result = self.on_client_request(message["method"], client_params or {})
                            except AcpClientRpcError as exc:
                                self._write({"id": message["id"], "error": {"code": exc.code, "message": exc.message}})
                            else:
                                self._write({"id": message["id"], "result": result if isinstance(result, dict) else {}})
                            continue
                        self._write({"id": message["id"], "error": {"code": -32601, "message": "Client method not supported"}})
                        raise RuntimeError(f"Unsupported ACP client request: {message['method']}")
                    continue
                msg_id = message.get("id")
                if msg_id == request_id and primary_result is None:
                    if "error" in message:
                        raise AcpRemoteError(method, message["error"])
                    result = message.get("result")
                    if not isinstance(result, dict):
                        raise ValueError(f"ACP {method} result must be an object.")
                    primary_result = result
                    self._primary_active = False
                    continue
                if msg_id in self._side_requests:
                    side_method, on_side_response = self._side_requests.pop(msg_id)
                    if "error" in message:
                        raise AcpRemoteError(side_method, message["error"])
                    side_result = message.get("result")
                    if not isinstance(side_result, dict):
                        raise ValueError(f"ACP {side_method} result must be an object.")
                    on_side_response(side_result)
                    continue
                raise ValueError("Unexpected ACP response id.")
            return primary_result
        finally:
            self._primary_active = False
            self._side_requests.clear()
