"""Multiplexed ACP v1 session client and shared OS process transport.

A single ``AcpSharedProcess`` owns one resident ``JsonlProcess`` (Broker-backed or local),
runs one stdout demultiplexer thread, and routes JSON-RPC responses, ``session/update``
notifications, and reverse-RPC client requests to isolated per-session ``AcpMuxSessionClient``
handles keyed by ACP ``sessionId``.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
import queue
import sys
import threading
import time
from typing import Any

from src.process_broker import (
    BrokerCommitUncertainError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
)
from src.runtime_cancellation import raise_if_cancel_requested
from .acp_client import AcpRemoteError
from .acp_host import AcpClientRpcError
from .contracts import HarnessDetachRequested
from .jsonl_process import JsonlProcess

_EARLY_UPDATE_LIMIT_PER_SID = 256
_EARLY_UPDATE_MAX_SIDS = 64
_BROKER_ACK_EVENT_INTERVAL = 128
_BROKER_ACK_TIME_INTERVAL = 2.0


@dataclass
class _PendingRpc:
    request_id: int
    method: str
    session_handle: AcpMuxSessionClient | None
    response_queue: queue.Queue[Any]


@dataclass
class SharedSessionMeta:
    node_directory: str
    graph_id: str
    node_id: str
    session_id: str
    acp_session_id: str = ""
    state: str = "ready"
    last_used_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_directory": self.node_directory,
            "graph_id": self.graph_id,
            "node_id": self.node_id,
            "session_id": self.session_id,
            "acp_session_id": self.acp_session_id,
            "state": self.state,
            "last_used_at": self.last_used_at,
        }


class AcpSharedProcess:
    """Own one multiplexed ACP child process shared across multiple sessions and nodes."""

    def __init__(
        self,
        *,
        pool_key: str,
        target_id: str,
        installation: str,
        installations: tuple[str, ...],
        argv: tuple[str, ...],
        signature_hash: str,
        transport: JsonlProcess,
        capabilities: dict[str, Any],
        steering_supported: bool,
        prompt_capabilities: dict[str, Any],
        initial_sequence: int = 0,
        lease_stack: ExitStack | None = None,
        on_dead: Callable[[AcpSharedProcess], None] | None = None,
    ) -> None:
        self.pool_key = pool_key
        self.target_id = target_id
        self.installation = installation
        self.installations = tuple(installations)
        self.argv = tuple(argv)
        self.signature_hash = signature_hash
        self.transport = transport
        self.capabilities = dict(capabilities)
        self.steering_supported = bool(steering_supported)
        self.prompt_capabilities = dict(prompt_capabilities)
        self.created_at = time.time()
        self.last_used_at = self.created_at
        self._lease_stack = lease_stack
        self._on_dead = on_dead

        self._write_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._sequence = int(initial_sequence or 0)
        self._pending_commit_ids: list[int] = []
        self._last_broker_ack_mono = time.monotonic()

        self._pending_rpcs: dict[int, _PendingRpc] = {}
        self._sessions_by_sid: dict[str, AcpMuxSessionClient] = {}
        self._handles_by_dir: dict[str, AcpMuxSessionClient] = {}
        self._early_updates: dict[str, deque[dict[str, Any]]] = {}
        self._terminal_owners: dict[str, str] = {}
        self._closed = threading.Event()
        self._terminal_error: BaseException | None = None

        self._dispatcher = threading.Thread(
            target=self._dispatch_loop,
            name=f"acp-mux-{target_id[:12]}",
            daemon=True,
        )
        self._dispatcher.start()

    @property
    def is_broker_backed(self) -> bool:
        return self.transport.is_broker_backed

    @property
    def broker_process_id(self) -> str:
        return self.transport.broker_process_id

    @property
    def writer_generation(self) -> int | None:
        return self.transport.writer_generation

    @property
    def pid(self) -> int | None:
        if self.transport.process is not None:
            return int(self.transport.process.pid)
        return None

    @property
    def supports_session_close(self) -> bool:
        session_caps = self.capabilities.get("sessionCapabilities")
        return isinstance(session_caps, dict) and "close" in session_caps

    def is_alive(self) -> bool:
        return not self._closed.is_set() and self.transport.is_alive()

    def touch(self) -> None:
        with self._state_lock:
            self.last_used_at = time.time()

    def session_snapshots(self) -> list[dict[str, Any]]:
        with self._state_lock:
            return [handle.meta.to_dict() for handle in self._handles_by_dir.values()]

    def active_session_count(self) -> int:
        with self._state_lock:
            return len(self._handles_by_dir)

    def has_running_session(self) -> bool:
        with self._state_lock:
            return any(handle.primary_request_active for handle in self._handles_by_dir.values())

    def register_handle(self, handle: AcpMuxSessionClient) -> None:
        with self._state_lock:
            self._handles_by_dir[handle.meta.node_directory] = handle
            self.last_used_at = time.time()

    def bind_session(self, sid: str, handle: AcpMuxSessionClient) -> list[dict[str, Any]]:
        with self._state_lock:
            self._sessions_by_sid[sid] = handle
            handle.meta.acp_session_id = sid
            early = list(self._early_updates.pop(sid, ()))
            self.last_used_at = time.time()
        self._sync_shared_metadata_best_effort()
        return early

    def unregister_handle(self, handle: AcpMuxSessionClient) -> None:
        with self._state_lock:
            if self._handles_by_dir.get(handle.meta.node_directory) is handle:
                self._handles_by_dir.pop(handle.meta.node_directory, None)
            sid = handle.bound_session_id
            if sid and self._sessions_by_sid.get(sid) is handle:
                self._sessions_by_sid.pop(sid, None)
                self._early_updates.pop(sid, None)
            stale_terms = [tid for tid, owner in self._terminal_owners.items() if owner == sid]
            for tid in stale_terms:
                self._terminal_owners.pop(tid, None)
            self.last_used_at = time.time()
        self._sync_shared_metadata_best_effort()

    def register_terminal_owner(self, terminal_id: str, sid: str) -> None:
        if terminal_id and sid:
            with self._state_lock:
                self._terminal_owners[terminal_id] = sid

    def unregister_terminal_owner(self, terminal_id: str) -> None:
        if terminal_id:
            with self._state_lock:
                self._terminal_owners.pop(terminal_id, None)

    def _sync_shared_metadata_best_effort(self) -> None:
        if not self.is_broker_backed or not self.is_alive():
            return
        snapshots = self.session_snapshots()
        try:
            with self._write_lock:
                if not self.is_alive() or self.transport.broker_superseded:
                    return
                self.transport.set_broker_metadata({"shared_sessions": snapshots}, merge=True)
        except Exception:
            pass

    def _next_id_and_send_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        session_handle: AcpMuxSessionClient | None,
        response_queue: queue.Queue[Any],
    ) -> int:
        if not self.is_alive():
            raise RuntimeError(f"Shared ACP process ({self.target_id}) is no longer alive.")
        with self._write_lock:
            self._sequence += 1
            request_id = self._sequence
            pending = _PendingRpc(
                request_id=request_id,
                method=method,
                session_handle=session_handle,
                response_queue=response_queue,
            )
            with self._state_lock:
                self._pending_rpcs[request_id] = pending
                self.last_used_at = time.time()
            try:
                self.transport.send_broker_rpc(
                    request_id,
                    method,
                    {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                )
            except BaseException:
                with self._state_lock:
                    self._pending_rpcs.pop(request_id, None)
                raise
            return request_id

    def write_frame(self, value: dict[str, Any]) -> None:
        if not self.is_alive():
            raise RuntimeError(f"Shared ACP process ({self.target_id}) is no longer alive.")
        with self._write_lock:
            self.transport.send({"jsonrpc": "2.0", **value})
        self.touch()

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.write_frame({"method": method, "params": params})

    def commit_broker_progress(self, *, best_effort: bool = False, force_ack: bool = False) -> None:
        if not self.is_broker_backed:
            return
        with self._write_lock:
            if self.transport.broker_superseded:
                if best_effort:
                    return
                raise BrokerStaleWriterError("Shared ACP broker writer ownership was superseded.")
            if self.transport.broker_stream_lost:
                if best_effort:
                    return
                raise BrokerStreamDisconnectedError("Shared ACP broker stdout subscription disconnected.")
            ids = list(self._pending_commit_ids)
            unacked = self.transport.applied_seq - self.transport.broker_acked_seq
            now_mono = time.monotonic()
            if not ids and not force_ack:
                if unacked <= 0:
                    return
                if (
                    unacked < _BROKER_ACK_EVENT_INTERVAL
                    and (now_mono - self._last_broker_ack_mono) < _BROKER_ACK_TIME_INTERVAL
                ):
                    return
            try:
                if ids:
                    self.transport.commit_broker_rpc(ids)
                    self._pending_commit_ids.clear()
                elif unacked > 0:
                    self.transport.ack_broker_seq()
                self._last_broker_ack_mono = now_mono
            except (BrokerStaleWriterError, BrokerStreamDisconnectedError, BrokerCommitUncertainError):
                if not best_effort:
                    raise
            except Exception as exc:
                if not best_effort:
                    raise
                print(f"[acp-mux] broker progress commit warning: {exc}", file=sys.stderr)

    def _enqueue_commit_id(self, request_id: int) -> None:
        with self._write_lock:
            self._pending_commit_ids.append(int(request_id))

    def _fail_all_waiters(self, error: BaseException | None) -> None:
        with self._state_lock:
            self._terminal_error = error
            pending = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
            handles = list(self._handles_by_dir.values())
        payload: Any = error if error is not None else None
        for rpc in pending:
            try:
                rpc.response_queue.put_nowait(("__eof__", payload))
            except queue.Full:
                pass
        for handle in handles:
            handle.enqueue_eof(payload)

    def _dispatch_loop(self) -> None:
        terminal_exc: BaseException | None = None
        try:
            while not self._closed.is_set():
                try:
                    value = self.transport.pop_inbox(timeout=0.1)
                except queue.Empty:
                    if self.transport.closed.is_set() or not self.transport.is_alive():
                        break
                    continue
                if value is None:
                    break
                if isinstance(value, BaseException):
                    terminal_exc = value
                    break
                if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
                    terminal_exc = ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
                    break
                self.transport.commit_applied_seq()
                self._route_frame(value)
        except BaseException as exc:
            terminal_exc = exc
        finally:
            self._closed.set()
            self._fail_all_waiters(terminal_exc)
            if self._on_dead is not None:
                try:
                    self._on_dead(self)
                except Exception:
                    pass

    def _route_frame(self, message: dict[str, Any]) -> None:
        if "method" in message:
            method = message["method"]
            if method == "session/update" and "id" not in message:
                params = message.get("params")
                if not isinstance(params, dict):
                    return
                sid = params.get("sessionId")
                if not isinstance(sid, str) or not sid:
                    return
                with self._state_lock:
                    handle = self._sessions_by_sid.get(sid)
                    if handle is None:
                        bucket = self._early_updates.get(sid)
                        if bucket is None:
                            if len(self._early_updates) >= _EARLY_UPDATE_MAX_SIDS:
                                oldest_key = next(iter(self._early_updates))
                                self._early_updates.pop(oldest_key, None)
                            bucket = deque(maxlen=_EARLY_UPDATE_LIMIT_PER_SID)
                            self._early_updates[sid] = bucket
                        bucket.append(params)
                        return
                handle.enqueue_update(params)
                return

            if "id" in message:
                params = message.get("params")
                sid = params.get("sessionId") if isinstance(params, dict) else None
                if not sid and isinstance(params, dict) and isinstance(params.get("terminalId"), str):
                    with self._state_lock:
                        sid = self._terminal_owners.get(params["terminalId"])
                with self._state_lock:
                    handle = self._sessions_by_sid.get(sid) if isinstance(sid, str) and sid else None
                if handle is not None and handle.enqueue_reverse_rpc(message):
                    return
                # Never block the shared dispatcher thread: respond asynchronously or reject immediately.
                threading.Thread(
                    target=self._handle_unrouted_or_oob_reverse_rpc,
                    args=(handle, message),
                    name=f"acp-mux-rpc-{self.target_id[:10]}",
                    daemon=True,
                ).start()
                return
            return

        msg_id = message.get("id")
        if isinstance(msg_id, int):
            with self._state_lock:
                pending = self._pending_rpcs.pop(msg_id, None)
            if pending is not None:
                self._enqueue_commit_id(msg_id)
                pending.response_queue.put(("__rpc_response__", msg_id, message))

    def _handle_unrouted_or_oob_reverse_rpc(
        self,
        handle: AcpMuxSessionClient | None,
        message: dict[str, Any],
    ) -> None:
        req_id = message["id"]
        method = message.get("method", "")
        params = message.get("params")
        try:
            if method == "session/request_permission":
                self.write_frame({"id": req_id, "result": {"outcome": {"outcome": "cancelled"}}})
                return
            if handle is not None and handle.on_client_request is not None:
                if params is not None and not isinstance(params, dict):
                    self.write_frame({"id": req_id, "error": {"code": -32602, "message": "Params must be an object"}})
                    return
                try:
                    result = handle.on_client_request(method, params or {})
                except AcpClientRpcError as exc:
                    self.write_frame({"id": req_id, "error": {"code": exc.code, "message": exc.message}})
                else:
                    if method == "terminal/create" and isinstance(result, dict) and isinstance(result.get("terminalId"), str):
                        self.register_terminal_owner(result["terminalId"], handle.bound_session_id)
                    elif method == "terminal/release" and isinstance(params, dict) and isinstance(params.get("terminalId"), str):
                        self.unregister_terminal_owner(params["terminalId"])
                    self.write_frame({"id": req_id, "result": result if isinstance(result, dict) else {}})
                return
            self.write_frame({"id": req_id, "error": {"code": -32601, "message": "Client method not supported"}})
        except Exception:
            pass

    def close_session_best_effort(self, sid: str, *, cancel_active: bool = False) -> None:
        if not sid or not self.is_alive():
            return
        if cancel_active:
            try:
                self.notify("session/cancel", {"sessionId": sid})
            except Exception:
                pass
        if not self.supports_session_close:
            return
        resp_q: queue.Queue[Any] = queue.Queue()
        try:
            req_id = self._next_id_and_send_rpc(
                "session/close",
                {"sessionId": sid},
                session_handle=None,
                response_queue=resp_q,
            )
            try:
                resp_q.get(timeout=5.0)
            except queue.Empty:
                with self._state_lock:
                    self._pending_rpcs.pop(req_id, None)
            self.commit_broker_progress(best_effort=True)
        except Exception:
            pass

    def detach(self, *, ack_cursor: bool = True) -> None:
        self._closed.set()
        try:
            if ack_cursor and self.is_broker_backed and not self.transport.broker_superseded:
                self.commit_broker_progress(best_effort=True, force_ack=True)
            self.transport.detach()
        finally:
            self._fail_all_waiters(None)
            self._release_lease()

    def close(self) -> None:
        self._closed.set()
        try:
            self.transport.close()
        finally:
            self._fail_all_waiters(None)
            self._release_lease()

    def _release_lease(self) -> None:
        if self._lease_stack is not None:
            stack = self._lease_stack
            self._lease_stack = None
            try:
                stack.close()
            except Exception:
                pass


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
        self._side_requests: dict[int, tuple[str, Callable[[dict[str, Any]], None]]] = {}
        self._bound_sid = ""
        self._closed = False
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self.shared.register_handle(self)

    @property
    def bound_session_id(self) -> str:
        return self._bound_sid

    @property
    def primary_request_active(self) -> bool:
        return self._primary_active

    @property
    def broker_process_id(self) -> str:
        return self.shared.broker_process_id

    @property
    def pid(self) -> int | None:
        return self.shared.pid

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
        self._side_requests[request_id] = (method, on_response)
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
                        side_method, on_side_response = self._side_requests.pop(msg_id)
                        self.shared.commit_broker_progress(best_effort=True)
                        if "error" in message:
                            raise AcpRemoteError(side_method, message["error"])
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
                outcome = permission_outcome(perm_params, on_permission)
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
