"""Bidirectional JSON-RPC over UTF-8 JSON Lines, with one dedicated input reader."""
from __future__ import annotations

from concurrent.futures import CancelledError, Future
import json
import logging
from threading import Lock
from typing import BinaryIO
from uuid import uuid4

from src.runtime_cancellation import CancellationSignal

RequestId = int | str
MAX_FRAME_BYTES = 16 * 1024 * 1024


class RpcError(RuntimeError):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.payload = {"code": code, "message": message}
        if data is not None:
            self.payload["data"] = data


def unknown_session(sid: str) -> RpcError:
    return RpcError(-32002, "Session not found or not active.", {"sessionId": sid})


def required_text(params: dict, field: str) -> str:
    value = params.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string.")
    return value


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON number {value}")


class Connection:
    def __init__(self, output: BinaryIO):
        self.output = output
        self._writer = Lock()
        self._pending: dict[str, Future] = {}
        self._lock = Lock()
        self.disconnected = CancellationSignal()

    def send(self, message: dict) -> None:
        frame = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, allow_nan=False,
                           separators=(",", ":")).encode("utf-8") + b"\n"
        with self._writer:
            self.output.write(frame)
            self.output.flush()

    def reply(self, rid: RequestId, result: dict) -> None:
        self.send({"id": rid, "result": result})

    def fail(self, rid: RequestId | None, exc: Exception) -> None:
        if isinstance(exc, RpcError):
            error = exc.payload
        elif isinstance(exc, ValueError):
            error = {"code": -32602, "message": str(exc)}
        else:
            logging.error("ACP request failed", exc_info=exc)
            error = {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}
        self.send({"id": rid, "error": error})

    def update(self, sid: str, update: dict) -> None:
        self.send({"method": "session/update", "params": {"sessionId": sid, "update": update}})

    def cleanup(self, method: str, params: dict) -> dict:
        if method not in {"terminal/kill", "terminal/release"}:
            raise ValueError("Only terminal cleanup may outlive a cancelled turn.")
        return self.request(self.disconnected, method, params, timeout=5)

    def request(self, cancel: CancellationSignal, method: str, params: dict, *, timeout=None) -> dict:
        if method == "terminal/create":
            # Collect the ID even when the turn is cancelled during creation.
            # The tool must then be able to terminate and release this terminal.
            if cancel.is_set():
                raise CancelledError()
            cancel, timeout = self.disconnected, 15
        rid = uuid4().hex
        waiting = Future()
        with self._lock:
            self._pending[rid] = waiting

        def abort():
            with self._lock:
                if self._pending.pop(rid, None) is not None:
                    waiting.cancel()

        unregister = cancel.register(abort)
        try:
            if cancel.is_set():
                raise CancelledError()
            self.send({"id": rid, "method": method, "params": params})
            return waiting.result(timeout=timeout)
        finally:
            unregister()
            abort()

    def _receive_response(self, msg: dict) -> None:
        with self._lock:
            waiting = self._pending.pop(msg["id"], None)
        if waiting is None:
            # A cancelled permission request may still receive its terminal reply.
            return
        result, error = msg.get("result"), msg.get("error")
        if isinstance(result, dict) and "error" not in msg:
            waiting.set_result(result)
        elif (isinstance(error, dict) and "result" not in msg and type(error.get("code")) is int
              and isinstance(error.get("message"), str)):
            waiting.set_exception(RpcError(error["code"], error["message"]))
        else:
            waiting.set_exception(RpcError(-32600, "Malformed ACP client response."))

    def read(self, stream: BinaryIO, dispatch) -> None:
        while raw := stream.readline(MAX_FRAME_BYTES + 1):
            if len(raw) > MAX_FRAME_BYTES:
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(MAX_FRAME_BYTES + 1)
                self.fail(None, RpcError(-32600, "ACP frame exceeds 16 MiB."))
                continue
            try:
                msg = json.loads(raw.decode("utf-8"), parse_constant=_invalid_constant)
            except (ValueError, RecursionError):
                self.fail(None, RpcError(-32700, "Invalid UTF-8 JSON."))
                continue
            if (not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0"
                    or ("id" in msg and type(msg["id"]) not in (int, str))):
                self.fail(None, RpcError(-32600, "Invalid JSON-RPC 2.0 object."))
                continue
            if "method" not in msg and "id" in msg and ("result" in msg or "error" in msg):
                self._receive_response(msg)
                continue
            if not isinstance(msg.get("method"), str) or "result" in msg or "error" in msg:
                self.fail(msg.get("id"), RpcError(-32600, "Invalid JSON-RPC method."))
                continue
            rid = msg.get("id")
            try:
                params = msg.get("params", {})
                if not isinstance(params, dict):
                    raise ValueError("ACP params must be an object.")
                result = dispatch(rid, msg["method"], params)
                if rid is not None and result is not None:
                    self.reply(rid, result)
            except Exception as exc:
                if rid is not None:
                    self.fail(rid, exc)
                else:
                    logging.warning("Invalid ACP notification %s: %s", msg["method"], exc)
