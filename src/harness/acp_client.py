"""ACP JSON-RPC contract over an owned resident JSONL process."""
from __future__ import annotations

from collections.abc import Callable
import queue
import sys
import time

from src.process_broker import (
    BrokerCommitUncertainError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
)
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

    def __init__(self, argv=None, *, on_update, on_client_request=None, on_close=None, initial_sequence: int = 0, **kwargs):
        super().__init__(argv, **kwargs)
        self.on_update = on_update
        self.on_client_request = on_client_request
        self.on_close = on_close
        self.sequence = int(initial_sequence or 0)
        self.protocol_version: int = 1
        self.tool_call_cancel_supported: bool = False
        self.tool_call_cancel_reason_supported: bool = False
        self._primary_active = False
        self.protocol_clean = True
        self._side_requests: dict[
            int, tuple[str, Callable[[dict], None], Callable[[AcpRemoteError], None] | None]
        ] = {}
        self._pending_commit_ids: list[int] = []
        self.broker_state_version: int = 0

    def commit_broker_progress(
        self,
        *,
        state_version: int | None = None,
        state_snapshot_id: str | None = None,
        metadata_patch: dict | None = None,
        best_effort: bool = False,
    ) -> dict | None:
        """Atomically commit locally completed RPC IDs, applied stdout cursor, state version, and metadata."""
        if not self.is_broker_backed:
            return None
        if self.broker_superseded:
            if best_effort:
                return None
            raise BrokerStaleWriterError("Cannot commit Broker progress after writer ownership was superseded.")
        if self.broker_stream_lost:
            if best_effort:
                return None
            raise BrokerStreamDisconnectedError(
                "Cannot commit Broker progress after stdout subscription disconnected."
            )
        if (
            not self._pending_commit_ids
            and metadata_patch is None
            and state_version is None
            and not self.is_alive()
        ):
            return None
        try:
            if self._pending_commit_ids:
                ids = list(self._pending_commit_ids)
                summary = self.commit_broker_rpc(
                    ids,
                    state_version=state_version,
                    state_snapshot_id=state_snapshot_id,
                    metadata_patch=metadata_patch,
                )
                self._pending_commit_ids.clear()
            else:
                summary = self.ack_broker_seq(
                    state_version=state_version,
                    state_snapshot_id=state_snapshot_id,
                    metadata_patch=metadata_patch,
                )
            if state_version is not None:
                raw_ver = summary.get("state_version") if isinstance(summary, dict) else None
                raw_snap = summary.get("state_snapshot_id") if isinstance(summary, dict) else None
                valid_ver = type(raw_ver) is int and raw_ver == int(state_version)
                valid_snap = (
                    state_snapshot_id is None
                    or (isinstance(raw_snap, str) and raw_snap == str(state_snapshot_id))
                )
                if not isinstance(summary, dict) or not valid_ver or not valid_snap:
                    raise BrokerCommitUncertainError(
                        f"Broker commit verification mismatch: expected version={state_version}, "
                        f"snapshot_id={state_snapshot_id!r}, got version={raw_ver!r}, snapshot_id={raw_snap!r}."
                    )
                self.broker_state_version = int(state_version)
            return summary
        except BrokerStaleWriterError:
            if not best_effort:
                raise
            return None
        except Exception as exc:
            if not best_effort:
                raise
            print(f"[acp-client] broker progress commit warning on detach: {exc}", file=sys.stderr)
            return None

    def sync_broker_state(self, *, best_effort: bool = False) -> None:
        self.commit_broker_progress(best_effort=best_effort)

    def detach(self, *, ack_cursor: bool = True):
        try:
            if ack_cursor and not self.broker_superseded:
                self.sync_broker_state(best_effort=True)
            super().detach()
        finally:
            if self.on_close is not None:
                on_close = self.on_close
                self.on_close = None
                on_close()

    @property
    def primary_request_active(self) -> bool:
        return self._primary_active

    def start_side_request(
        self,
        method: str,
        params: dict,
        on_response: Callable[[dict], None],
        *,
        on_error: Callable[[AcpRemoteError], None] | None = None,
    ) -> int:
        if not self._primary_active:
            raise RuntimeError("Cannot start an ACP side request without an active primary request.")
        self.sequence += 1
        request_id = self.sequence
        self._side_requests[request_id] = (method, on_response, on_error)
        self.send_broker_rpc(
            request_id,
            method,
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
        )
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

    def settle_inflight_requests(
        self,
        session_id: str,
        inflight: dict[str, str],
        *,
        timeout: float = 15.0,
    ) -> None:
        """Cancel and drain unresolved JSON-RPC requests left behind by an abrupt server exit."""
        pending_ids = {int(raw_id): str(method or "") for raw_id, method in inflight.items()}
        if not pending_ids:
            return
        started = time.monotonic()
        deadline = started + max(0.2, float(timeout))
        cancel_at = started + 0.05
        cancel_sent = False
        prompt_pending = any(method == "session/prompt" for method in pending_ids.values())
        draining_backlog = True

        while pending_ids:
            self._raise_if_detach_requested()
            raise_if_cancel_requested(self.cancel_source)
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise RuntimeError(
                    f"Interrupted ACP request(s) {sorted(pending_ids)} did not settle within {timeout:g}s."
                )
            if not cancel_sent and prompt_pending and (not draining_backlog or now >= cancel_at):
                self.notify("session/cancel", {"sessionId": session_id})
                cancel_sent = True
            try:
                if draining_backlog:
                    value = self.pop_inbox(nowait=True)
                else:
                    value = self.pop_inbox(timeout=min(0.05, remaining))
            except queue.Empty:
                if draining_backlog:
                    draining_backlog = False
                    continue
                if self.closed.is_set() or not self.is_alive():
                    raise RuntimeError("ACP child exited while settling interrupted request(s).")
                continue
            if value is None:
                raise RuntimeError("ACP child exited before settling interrupted request(s).")
            if isinstance(value, Exception):
                raise value
            if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
                raise ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
            if "method" in value:
                if value["method"] == "session/update" and "id" not in value:
                    update_params = value.get("params")
                    if isinstance(update_params, dict):
                        self.on_update(update_params)
                    self.commit_applied_seq()
                elif "id" in value:
                    if value["method"] == "session/request_permission":
                        self._write({"id": value["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                    else:
                        self._write({
                            "id": value["id"],
                            "error": {"code": -32000, "message": "Client restarted; interrupted request cancelled"},
                        })
                    self.commit_applied_seq()
                continue
            msg_id = value.get("id")
            if isinstance(msg_id, int) and msg_id in pending_ids:
                pending_ids.pop(msg_id, None)
                self.commit_applied_seq()
                self._pending_commit_ids.append(msg_id)
                continue
            raise ValueError(f"Unexpected ACP response id {msg_id!r} while settling interrupted requests.")

    def drain_updates(self, *, timeout: float = 0.0, stop_when: Callable[[], bool] | None = None) -> None:
        """Consume asynchronous session/update notifications outside an active request."""
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot drain ACP updates while a request is still pending.")
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if stop_when is not None and stop_when():
                return
            self._raise_if_detach_requested()
            raise_if_cancel_requested(self.cancel_source)
            remaining = deadline - time.monotonic()
            try:
                if remaining > 0:
                    value = self.pop_inbox(timeout=min(0.05, remaining))
                else:
                    value = self.pop_inbox(nowait=True)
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
                self.commit_applied_seq()
            elif "method" in value and "id" in value:
                self._write({"id": value["id"], "error": {"code": -32601, "message": "Client method not supported"}})
                self.commit_applied_seq()
            elif "method" in value and "id" not in value:
                self.commit_applied_seq()
            elif "id" in value:
                raise ValueError(f"Unexpected ACP response id {value.get('id')!r} outside an active request.")

    def _dispatch_incoming_method(
        self,
        message: dict,
        *,
        allow_permission: bool,
        session: object,
        on_permission=None,
        on_checkpoint=None,
    ) -> None:
        if message["method"] == "session/update" and "id" not in message:
            update_params = message.get("params")
            if not isinstance(update_params, dict):
                raise ValueError("ACP session/update requires params.")
            self.on_update(update_params)
            self.commit_applied_seq()
            if on_checkpoint is not None:
                on_checkpoint()
            return
        if "id" not in message:
            self.commit_applied_seq()
            return
        if message["method"] == "session/request_permission":
            perm_params = message.get("params")
            if on_permission is not None:
                if (
                    not allow_permission
                    or not session
                    or not isinstance(perm_params, dict)
                    or perm_params.get("sessionId") != session
                ):
                    raise ValueError("Unexpected ACP permission request outside the active session.")
                from .acp_permission import permission_outcome
                outcome = permission_outcome(
                    perm_params,
                    on_permission,
                    protocol_version=self.protocol_version,
                )
                self._write({"id": message["id"], "result": {"outcome": outcome}})
                self.commit_applied_seq()
                if on_checkpoint is not None:
                    on_checkpoint()
                return
            if isinstance(perm_params, dict) and self.allow_tool_once(perm_params):
                options = [o for o in perm_params["options"] if o["kind"] == "allow_once"]
                if len(options) != 1 or not isinstance(options[0]["optionId"], str) or not options[0]["optionId"]:
                    raise ValueError("ACP requires one explicit allow_once option.")
                self._write({"id": message["id"], "result": {"outcome": {
                    "outcome": "selected", "optionId": options[0]["optionId"]}}})
                self.commit_applied_seq()
                if on_checkpoint is not None:
                    on_checkpoint()
                return
            self._write({"id": message["id"], "result": {"outcome": {"outcome": "cancelled"}}})
            self.commit_applied_seq()
            raise RuntimeError("ACP runtime requested interactive permission; this node supports unattended execution only.")
        if self.on_client_request is not None:
            client_params = message.get("params")
            if client_params is not None and not isinstance(client_params, dict):
                self._write({"id": message["id"], "error": {"code": -32602, "message": "Params must be an object"}})
                self.commit_applied_seq()
                if on_checkpoint is not None:
                    on_checkpoint()
                return
            try:
                result = self.on_client_request(message["method"], client_params or {})
            except AcpClientRpcError as exc:
                self._write({"id": message["id"], "error": {"code": exc.code, "message": exc.message}})
            else:
                self._write({"id": message["id"], "result": result if isinstance(result, dict) else {}})
            self.commit_applied_seq()
            if on_checkpoint is not None:
                on_checkpoint()
            return
        self._write({"id": message["id"], "error": {"code": -32601, "message": "Client method not supported"}})
        self.commit_applied_seq()
        raise RuntimeError(f"Unsupported ACP client request: {message['method']}")

    def _dispatch_side_response(self, msg_id: int, message: dict, *, on_checkpoint=None) -> bool:
        if msg_id not in self._side_requests:
            return False
        side_method, on_side_response, on_side_error = self._side_requests.pop(msg_id)
        self.commit_applied_seq()
        self._pending_commit_ids.append(msg_id)
        if "error" in message:
            err = AcpRemoteError(side_method, message["error"])
            if on_side_error is not None:
                on_side_error(err)
                if on_checkpoint is not None:
                    on_checkpoint()
                return True
            raise err
        side_result = message.get("result")
        if not isinstance(side_result, dict):
            raise ValueError(f"ACP {side_method} result must be an object.")
        on_side_response(side_result)
        if on_checkpoint is not None:
            on_checkpoint()
        return True

    def drive_until(
        self,
        session_id: str,
        is_done: Callable[[], bool],
        *,
        on_poll=None,
        on_permission=None,
        on_checkpoint=None,
    ) -> None:
        """Pump ACP v2 updates, reverse-RPC requests, and side requests until `is_done()` is true."""
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot drive ACP turn while another request is still pending.")
        self._primary_active = True
        self.protocol_clean = False
        try:
            while not is_done() or self._side_requests:
                if is_done() and not self._side_requests:
                    break
                active_poll = on_poll if not is_done() else None
                message = self.receive(on_poll=active_poll, auto_commit=False)
                if message.get("jsonrpc") != "2.0":
                    raise ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
                if "method" in message:
                    self._dispatch_incoming_method(
                        message,
                        allow_permission=not is_done(),
                        session=session_id,
                        on_permission=on_permission,
                        on_checkpoint=on_checkpoint,
                    )
                    continue
                msg_id = message.get("id")
                if isinstance(msg_id, int) and self._dispatch_side_response(
                    msg_id, message, on_checkpoint=on_checkpoint
                ):
                    continue
                raise ValueError("Unexpected ACP response id.")
            self.protocol_clean = True
        finally:
            self._primary_active = False
            self._side_requests.clear()

    def request(self, method: str, params: dict, *, on_poll=None, on_permission=None, on_checkpoint=None) -> dict:
        if self._primary_active or self._side_requests:
            raise RuntimeError("Cannot start an ACP request while another request is still pending.")
        session = params.get('sessionId')
        self.sequence += 1
        request_id = self.sequence
        self._primary_active = True
        self.protocol_clean = False
        primary_result: dict | None = None
        try:
            self.send_broker_rpc(
                request_id,
                method,
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            )
            while primary_result is None or self._side_requests:
                message = self.receive(on_poll=on_poll if primary_result is None else None, auto_commit=False)
                if message.get("jsonrpc") != "2.0":
                    raise ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
                if "method" in message:
                    self._dispatch_incoming_method(
                        message,
                        allow_permission=(primary_result is None and method == "session/prompt"),
                        session=session,
                        on_permission=on_permission,
                        on_checkpoint=on_checkpoint,
                    )
                    continue
                msg_id = message.get("id")
                if msg_id == request_id and primary_result is None:
                    self.commit_applied_seq()
                    self._pending_commit_ids.append(request_id)
                    if "error" in message:
                        self.protocol_clean = not self._side_requests
                        raise AcpRemoteError(method, message["error"])
                    result = message.get("result")
                    if not isinstance(result, dict):
                        raise ValueError(f"ACP {method} result must be an object.")
                    primary_result = result
                    self._primary_active = False
                    continue
                if isinstance(msg_id, int) and self._dispatch_side_response(
                    msg_id, message, on_checkpoint=on_checkpoint
                ):
                    continue
                raise ValueError("Unexpected ACP response id.")
            self.protocol_clean = True
            return primary_result
        finally:
            self._primary_active = False
            self._side_requests.clear()
