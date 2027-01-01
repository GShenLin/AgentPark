"""Per-session ACP client facade multiplexed over one shared ``AcpSharedProcess``."""
from __future__ import annotations

from collections.abc import Callable
import queue
import threading
import time
from typing import TYPE_CHECKING, Any

from src.runtime_cancellation import raise_if_cancel_requested
from .acp_client import AcpRemoteError
from .acp_host import AcpClientRpcError
from .acp_mux import SharedSessionMeta
from .contracts import HarnessDetachRequested

if TYPE_CHECKING:
    from .acp_mux import AcpSharedProcess


class AcpMuxSessionClient:
    """Per-session ACP client facade multiplexed over one ``AcpSharedProcess``."""

    is_broker_backed = False
    is_multiplexed = True

    def __init__(
        self,
        shared: AcpSharedProcess,
        *,
        node_directory: str,
        graph_id: str,
        node_id: str,
        session_id: str,
        on_update: Callable[[dict[str, Any]], None],
        on_client_request: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        on_close: Callable[[], None] | None = None,
        cancel_source: object = None,
        detach_source: object = None,
    ) -> None:
        self.shared = shared
        self.meta = SharedSessionMeta(
            node_directory=node_directory,
            graph_id=graph_id,
            node_id=node_id,
            session_id=session_id,
        )
        self.on_update = on_update
        self.on_client_request = on_client_request
        self.on_close = on_close
        self.cancel_source = cancel_source
        self.detach_source = detach_source
        self.protocol_clean = True
        self._primary_active = False
        self._unsettled_prompt = False
        self._in_request_loop = False
        self._side_requests: dict[
            int, tuple[str, Callable[[dict[str, Any]], None], Callable[[AcpRemoteError], None] | None]
        ] = {}
        self._bound_sid = ""
        self._closed = False
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self.shared.register_handle(self)

    @property
    def bound_session_id(self) -> str:
        return self._bound_sid

    @property
    def protocol_version(self) -> int:
        return int(getattr(self.shared, "protocol_version", 1) or 1)

    @property
    def tool_call_cancel_supported(self) -> bool:
        return bool(getattr(self.shared, "tool_call_cancel_supported", self.protocol_version >= 2))

    @property
    def tool_call_cancel_reason_supported(self) -> bool:
        return bool(getattr(self.shared, "tool_call_cancel_reason_supported", False))

    @property
    def primary_request_active(self) -> bool:
        return self._primary_active

    @property
    def broker_process_id(self) -> str:
        return self.shared.broker_process_id

    @property
    def pid(self) -> int | None:
        return self.shared.pid

    @property
    def expected_broker_exit(self) -> bool:
        return self.shared.expected_broker_exit

    def allow_tool_once(self, params: dict) -> bool:
        return False

    def set_cancel_source(self, cancel_source) -> None:
        self.cancel_source = cancel_source

    def set_detach_source(self, detach_source) -> None:
        self.detach_source = detach_source

    def is_alive(self) -> bool:
        return not self._closed and self.shared.is_alive()

    def is_in_request_loop(self) -> bool:
        with self._lock:
            return self._in_request_loop

    def bind_session(self, sid: str) -> None:
        self._bound_sid = sid
        early = self.shared.bind_session(sid, self)
        for params in early:
            self._inbox.put(("__update__", params))

    def enqueue_update(self, params: dict[str, Any]) -> None:
        if not self._closed:
            self._inbox.put(("__update__", params))

    def enqueue_reverse_rpc(self, message: dict[str, Any]) -> bool:
        with self._lock:
            if self._closed or not self._in_request_loop:
                return False
            self._inbox.put(("__reverse_rpc__", message))
            return True

    def enqueue_eof(self, error: BaseException | None) -> None:
        self._inbox.put(("__eof__", error))

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._raise_if_interrupted()
        self.shared.notify(method, params)

    def start_side_request(
        self,
        method: str,
        params: dict[str, Any],
        on_response: Callable[[dict[str, Any]], None],
        *,
        on_error: Callable[[AcpRemoteError], None] | None = None,
    ) -> int:
        if not self._primary_active:
            raise RuntimeError("Cannot start an ACP side request without an active primary request.")
        self._raise_if_interrupted()
        request_id = self.shared._next_id_and_send_rpc(
            method,
            params,
            session_handle=self,
            response_queue=self._inbox,
        )
        self._side_requests[request_id] = (method, on_response, on_error)
        return request_id

    def _raise_if_interrupted(self) -> None:
        detach_src = self.detach_source
        if detach_src is not None:
            is_set = getattr(detach_src, "is_set", None)
            if callable(is_set) and is_set():
                raise HarnessDetachRequested("Control-plane detach requested.")
        raise_if_cancel_requested(self.cancel_source)

    def drain_updates(
        self,
        *,
        timeout: float = 0.0,
        stop_when: Callable[[], bool] | None = None,
    ) -> None:
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot drain ACP updates while a request is still pending.")
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if stop_when is not None and stop_when():
                return
            self._raise_if_interrupted()
            remaining = deadline - time.monotonic()
            try:
                item = self._inbox.get(timeout=min(0.05, remaining)) if remaining > 0 else self._inbox.get_nowait()
            except queue.Empty:
                if self._closed or remaining <= 0:
                    return
                continue
            kind = item[0]
            if kind == "__update__":
                self.on_update(item[1])
            elif kind == "__eof__":
                self._inbox.put(item)
                return
            elif kind == "__reverse_rpc__":
                self.shared._handle_unrouted_or_oob_reverse_rpc(self, item[1])

    def drive_until(
        self,
        session_id: str,
        is_done: Callable[[], bool],
        *,
        on_poll=None,
        on_permission=None,
        on_checkpoint=None,
    ) -> None:
        """Pump multiplexed ACP v2 updates, reverse-RPC requests, and side requests until `is_done()` is true."""
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot drive ACP turn while another request is still pending.")
        if self._closed or not self.shared.is_alive():
            raise RuntimeError("Shared ACP session client is closed.")
        self._primary_active = True
        self._unsettled_prompt = True
        self.protocol_clean = False
        self.meta.state = "running"
        self.meta.last_used_at = time.time()
        with self._lock:
            self._in_request_loop = True
        try:
            while not is_done() or self._side_requests:
                self._raise_if_interrupted()
                if on_poll is not None and not is_done():
                    on_poll()
                if is_done() and not self._side_requests:
                    break
                try:
                    item = self._inbox.get(timeout=0.05)
                except queue.Empty:
                    if self._closed or not self.shared.is_alive():
                        raise RuntimeError("Shared ACP process exited before completing the turn.")
                    continue
                kind = item[0]
                if kind == "__eof__":
                    err = item[1]
                    if isinstance(err, BaseException):
                        raise err
                    raise RuntimeError("Shared ACP process exited before completing the turn.")
                if kind == "__update__":
                    self.on_update(item[1])
                    self.shared.commit_broker_progress(best_effort=True)
                    if on_checkpoint is not None:
                        on_checkpoint()
                    continue
                if kind == "__reverse_rpc__":
                    self._handle_reverse_rpc(
                        item[1],
                        active_method="session/prompt",
                        active_session=session_id,
                        primary_done=is_done(),
                        on_permission=on_permission,
                    )
                    self.shared.commit_broker_progress(best_effort=True)
                    if on_checkpoint is not None:
                        on_checkpoint()
                    continue
                if kind == "__rpc_response__":
                    _, msg_id, message = item
                    if msg_id in self._side_requests:
                        side_method, on_side_response, on_side_error = self._side_requests.pop(msg_id)
                        self.shared.commit_broker_progress(best_effort=True)
                        if "error" in message:
                            err = AcpRemoteError(side_method, message["error"])
                            if on_side_error is not None:
                                on_side_error(err)
                                if on_checkpoint is not None:
                                    on_checkpoint()
                                continue
                            raise err
                        side_result = message.get("result")
                        if not isinstance(side_result, dict):
                            raise ValueError(f"ACP {side_method} result must be an object.")
                        on_side_response(side_result)
                        if on_checkpoint is not None:
                            on_checkpoint()
                        continue
                    raise ValueError(f"Unexpected ACP response id {msg_id!r}.")
            self._unsettled_prompt = False
            self.protocol_clean = True
            self.shared.commit_broker_progress(best_effort=True)
        finally:
            self._primary_active = False
            self._side_requests.clear()
            with self._lock:
                self._in_request_loop = False
            self.meta.state = "ready" if self.is_alive() else "stopped"
            self.meta.last_used_at = time.time()

    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        on_poll=None,
        on_permission=None,
        on_checkpoint=None,
    ) -> dict[str, Any]:
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot start an ACP request while another request is still pending.")
        if self._closed or not self.shared.is_alive():
            raise RuntimeError("Shared ACP session client is closed.")
        session = params.get("sessionId")
        self._primary_active = True
        if method == "session/prompt":
            self._unsettled_prompt = True
        self.protocol_clean = False
        self.meta.state = "running"
        self.meta.last_used_at = time.time()
        with self._lock:
            self._in_request_loop = True
        primary_result: dict[str, Any] | None = None
        try:
            self._raise_if_interrupted()
            request_id = self.shared._next_id_and_send_rpc(
                method,
                params,
                session_handle=self,
                response_queue=self._inbox,
            )
            while primary_result is None or self._side_requests:
                self._raise_if_interrupted()
                if on_poll is not None and primary_result is None:
                    on_poll()
                try:
                    item = self._inbox.get(timeout=0.05)
                except queue.Empty:
                    if self._closed or not self.shared.is_alive():
                        raise RuntimeError("Shared ACP process exited before completing the request.")
                    continue
                kind = item[0]
                if kind == "__eof__":
                    err = item[1]
                    if isinstance(err, BaseException):
                        raise err
                    raise RuntimeError("Shared ACP process exited before completing the request.")
                if kind == "__update__":
                    self.on_update(item[1])
                    self.shared.commit_broker_progress(best_effort=True)
                    if on_checkpoint is not None:
                        on_checkpoint()
                    continue
                if kind == "__reverse_rpc__":
                    self._handle_reverse_rpc(
                        item[1],
                        active_method=method,
                        active_session=session,
                        primary_done=primary_result is not None,
                        on_permission=on_permission,
                    )
                    self.shared.commit_broker_progress(best_effort=True)
                    if on_checkpoint is not None:
                        on_checkpoint()
                    continue
                if kind == "__rpc_response__":
                    _, msg_id, message = item
                    if msg_id == request_id and primary_result is None:
                        self.shared.commit_broker_progress(best_effort=True)
                        if "error" in message:
                            self.protocol_clean = not self._side_requests
                            raise AcpRemoteError(method, message["error"])
                        result = message.get("result")
                        if not isinstance(result, dict):
                            raise ValueError(f"ACP {method} result must be an object.")
                        primary_result = result
                        self._primary_active = False
                        self._unsettled_prompt = False
                        continue
                    if msg_id in self._side_requests:
                        side_method, on_side_response, on_side_error = self._side_requests.pop(msg_id)
                        self.shared.commit_broker_progress(best_effort=True)
                        if "error" in message:
                            err = AcpRemoteError(side_method, message["error"])
                            if on_side_error is not None:
                                on_side_error(err)
                                if on_checkpoint is not None:
                                    on_checkpoint()
                                continue
                            raise err
                        side_result = message.get("result")
                        if not isinstance(side_result, dict):
                            raise ValueError(f"ACP {side_method} result must be an object.")
                        on_side_response(side_result)
                        if on_checkpoint is not None:
                            on_checkpoint()
                        continue
                    raise ValueError(f"Unexpected ACP response id {msg_id!r}.")
            self.protocol_clean = True
            self.shared.commit_broker_progress(best_effort=True)
            return primary_result
        finally:
            self._primary_active = False
            self._side_requests.clear()
            with self._lock:
                self._in_request_loop = False
            self.meta.state = "ready" if self.is_alive() else "stopped"
            self.meta.last_used_at = time.time()

    def _handle_reverse_rpc(
        self,
        message: dict[str, Any],
        *,
        active_method: str,
        active_session: Any,
        primary_done: bool,
        on_permission=None,
    ) -> None:
        method = message["method"]
        req_id = message["id"]
        if method == "session/request_permission":
            perm_params = message.get("params")
            if on_permission is not None:
                if (
                    primary_done
                    or active_method != "session/prompt"
                    or not active_session
                    or not isinstance(perm_params, dict)
                    or perm_params.get("sessionId") != active_session
                ):
                    raise ValueError("Unexpected ACP permission request outside the active session.")
                from .acp_permission import permission_outcome
                outcome = permission_outcome(
                    perm_params,
                    on_permission,
                    protocol_version=self.protocol_version,
                )
                self.shared.write_frame({"id": req_id, "result": {"outcome": outcome}})
                return
            if isinstance(perm_params, dict) and self.allow_tool_once(perm_params):
                options = [o for o in perm_params["options"] if o["kind"] == "allow_once"]
                if len(options) != 1 or not isinstance(options[0]["optionId"], str) or not options[0]["optionId"]:
                    raise ValueError("ACP requires one explicit allow_once option.")
                self.shared.write_frame({
                    "id": req_id,
                    "result": {"outcome": {"outcome": "selected", "optionId": options[0]["optionId"]}},
                })
                return
            self.shared.write_frame({"id": req_id, "result": {"outcome": {"outcome": "cancelled"}}})
            raise RuntimeError("ACP runtime requested interactive permission; this node supports unattended execution only.")

        if self.on_client_request is not None:
            client_params = message.get("params")
            if client_params is not None and not isinstance(client_params, dict):
                self.shared.write_frame({"id": req_id, "error": {"code": -32602, "message": "Params must be an object"}})
                return
            try:
                result = self.on_client_request(method, client_params or {})
            except AcpClientRpcError as exc:
                self.shared.write_frame({"id": req_id, "error": {"code": exc.code, "message": exc.message}})
            else:
                if method == "terminal/create" and isinstance(result, dict) and isinstance(result.get("terminalId"), str):
                    self.shared.register_terminal_owner(result["terminalId"], self._bound_sid)
                elif method == "terminal/release" and isinstance(client_params, dict) and isinstance(client_params.get("terminalId"), str):
                    self.shared.unregister_terminal_owner(client_params["terminalId"])
                self.shared.write_frame({"id": req_id, "result": result if isinstance(result, dict) else {}})
            return

        self.shared.write_frame({"id": req_id, "error": {"code": -32601, "message": "Client method not supported"}})
        raise RuntimeError(f"Unsupported ACP client request: {method}")

    def detach(self, *, ack_cursor: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.shared.unregister_handle(self)
            if ack_cursor:
                self.shared.commit_broker_progress(best_effort=True)
        finally:
            self._invoke_on_close()

    def close(self) -> None:
        if self._closed:
            return
        was_active = self._primary_active or self._unsettled_prompt
        sid = self._bound_sid
        self._closed = True
        self._unsettled_prompt = False
        try:
            if sid:
                self.shared.close_session_best_effort(sid, cancel_active=was_active)
            self.shared.unregister_handle(self)
        finally:
            self._invoke_on_close()

    def _invoke_on_close(self) -> None:
        if self.on_close is not None:
            cb = self.on_close
            self.on_close = None
            cb()
