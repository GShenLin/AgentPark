"""Client for AgentPark's independent local Process Broker."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from typing import Any

from src.file_transaction import LockBusyError, interprocess_file_lock
from .os_child import launch_broker_daemon_process, pid_alive
from .protocol import (
    BROKER_PROTOCOL_VERSION,
    BrokerCommitUncertainError,
    BrokerConflictError,
    BrokerEndpoint,
    BrokerError,
    BrokerProtocolMismatchError,
    BrokerStaleWriterError,
    BrokerUnavailableError,
    MAX_WIRE_FRAME_BYTES,
    broker_lock_path,
    broker_log_path,
    broker_state_path,
    read_frame,
    send_frame,
)
from .subscription import ProcessSubscription

_DEFAULT_TIMEOUT = 10.0
_BROKER_LAUNCH_TIMEOUT = 12.0


class ProcessBrokerClient:
    """Authenticated TCP client for one workspace's local Process Broker."""

    def __init__(
        self,
        workspace_root: str,
        *,
        endpoint: BrokerEndpoint | None = None,
        auto_launch: bool = True,
    ) -> None:
        self.workspace_root = os.path.abspath(workspace_root)
        self._endpoint: BrokerEndpoint | None = endpoint
        self._auto_launch = auto_launch
        self._lock = threading.RLock()

    def _read_disk_endpoint(self, *, raise_on_mismatch: bool = False) -> BrokerEndpoint | None:
        path = broker_state_path(self.workspace_root)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            endpoint = BrokerEndpoint.from_dict(data)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, BrokerError):
            return None
        if os.path.normcase(endpoint.workspace_root) != os.path.normcase(self.workspace_root):
            return None
        if endpoint.protocol_version != BROKER_PROTOCOL_VERSION:
            if raise_on_mismatch and pid_alive(endpoint.pid):
                raise BrokerProtocolMismatchError(
                    f"Running Process Broker PID {endpoint.pid} uses protocol v{endpoint.protocol_version}, "
                    f"but this control plane requires v{BROKER_PROTOCOL_VERSION}. "
                    "Perform a full workspace shutdown to upgrade the broker safely without losing processes."
                )
            return None
        return endpoint

    def _raw_rpc(self, endpoint: BrokerEndpoint, payload: dict[str, Any], *, timeout: float = _DEFAULT_TIMEOUT) -> dict[str, Any]:
        sock = socket.create_connection((endpoint.host, endpoint.port), timeout=timeout)
        try:
            sock.settimeout(timeout)
            rfile = sock.makefile("rb")
            try:
                send_frame(sock, {"token": endpoint.token, **payload})
                reply = read_frame(rfile)
            finally:
                rfile.close()
        finally:
            sock.close()
        if reply is None:
            raise BrokerUnavailableError("Process broker closed connection without replying.")
        return reply

    def _ping_endpoint(self, endpoint: BrokerEndpoint, *, allow_draining: bool = False) -> bool:
        try:
            reply = self._raw_rpc(endpoint, {"op": "ping"}, timeout=2.0)
            self._decode_reply(reply)
        except (OSError, BrokerError):
            return False
        proto = reply.get("protocol_version")
        if type(proto) is not int or proto != BROKER_PROTOCOL_VERSION:
            return False
        if "draining" not in reply or type(reply["draining"]) is not bool:
            return False
        if not allow_draining and reply["draining"]:
            return False
        return True

    def _launch_daemon(self) -> None:
        launch_broker_daemon_process(self.workspace_root)

    def peek_endpoint(self, *, allow_draining: bool = False) -> BrokerEndpoint | None:
        with self._lock:
            if self._endpoint is not None and self._ping_endpoint(self._endpoint, allow_draining=allow_draining):
                return self._endpoint
            disk = self._read_disk_endpoint()
            if disk is not None and self._ping_endpoint(disk, allow_draining=allow_draining):
                self._endpoint = disk
                return disk
            if not allow_draining:
                self._endpoint = None
            return None

    def ensure_endpoint(self, *, verify_cached: bool = False) -> BrokerEndpoint:
        with self._lock:
            if self._endpoint is not None and not verify_cached:
                return self._endpoint
            if self._endpoint is not None and self._ping_endpoint(self._endpoint):
                return self._endpoint
            disk = self._read_disk_endpoint(raise_on_mismatch=True)
            if disk is not None:
                if self._ping_endpoint(disk, allow_draining=False):
                    self._endpoint = disk
                    return disk
                if self._ping_endpoint(disk, allow_draining=True):
                    raise BrokerUnavailableError(
                        f"Process broker PID {disk.pid} is draining after incomplete shutdown; "
                        "retry admin close/shutdown before starting new work."
                    )
            if not self._auto_launch:
                raise BrokerUnavailableError(f"Process broker is not running for {self.workspace_root}")
            self._launch_daemon()
            deadline = time.monotonic() + _BROKER_LAUNCH_TIMEOUT
            while time.monotonic() < deadline:
                candidate = self._read_disk_endpoint(raise_on_mismatch=True)
                if candidate is not None and self._ping_endpoint(candidate):
                    self._endpoint = candidate
                    return candidate
                time.sleep(0.05)
            raise BrokerUnavailableError(
                f"Timed out waiting for process broker startup ({broker_log_path(self.workspace_root)})"
            )

    def _decode_reply(self, reply: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(reply, dict):
            raise BrokerCommitUncertainError("Broker returned non-object reply envelope.")
        ok = reply.get("ok")
        if type(ok) is not bool:
            raise BrokerCommitUncertainError(f"Broker returned malformed reply envelope (ok={ok!r}).")
        if ok is True:
            if "error" in reply or "error_code" in reply:
                raise BrokerCommitUncertainError("Broker returned contradictory ok=True reply with error fields.")
            return reply
        raw_error = reply.get("error")
        if (
            not isinstance(raw_error, str)
            or not raw_error.strip()
            or "process" in reply
            or "processes" in reply
            or "subscribed" in reply
        ):
            raise BrokerCommitUncertainError("Broker returned malformed or contradictory ok=False reply envelope.")
        if "error_code" in reply:
            raw_code = reply["error_code"]
            if not isinstance(raw_code, str) or not raw_code.strip():
                raise BrokerCommitUncertainError(
                    f"Broker returned malformed error_code {raw_code!r} in ok=False reply envelope."
                )
            code = raw_code.strip()
        else:
            code = ""
        message = raw_error.strip()
        if code == "already_exists":
            raise BrokerConflictError(message)
        if code == "stale_writer":
            raise BrokerStaleWriterError(message)
        raise BrokerError(message)

    def broker_host_lock_or_pid_active(self) -> bool:
        """Return True when cached broker PID is alive, OS lock is held, disk PID is alive, or state is uncertain.

        Always directly probes the OS exclusive lock without os.path.isdir/os.path.isfile short-circuits;
        only confirmed free lock AND confirmed absent/dead host PID may return False.
        """
        with self._lock:
            cached = self._endpoint
        if cached is not None and pid_alive(cached.pid):
            return True
        lock_path = broker_lock_path(self.workspace_root)
        try:
            with interprocess_file_lock(lock_path, blocking=False):
                pass
        except (LockBusyError, OSError):
            return True
        path = broker_state_path(self.workspace_root)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return False
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return True
        try:
            endpoint = BrokerEndpoint.from_dict(data)
        except BrokerError:
            return True
        if os.path.normcase(endpoint.workspace_root) != os.path.normcase(self.workspace_root):
            return True
        return pid_alive(endpoint.pid)

    def has_live_disk_broker_pid(self) -> bool:
        return self.broker_host_lock_or_pid_active()

    def _call(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = _DEFAULT_TIMEOUT,
        allow_launch: bool = True,
        allow_draining: bool = False,
    ) -> dict[str, Any]:
        endpoint = self.peek_endpoint(allow_draining=True) if allow_draining else None
        if endpoint is None:
            endpoint = self.ensure_endpoint() if allow_launch else self.peek_endpoint(allow_draining=allow_draining)
        if endpoint is None:
            raise BrokerUnavailableError(f"Process broker is not running for {self.workspace_root}")
        try:
            reply = self._raw_rpc(endpoint, payload, timeout=timeout)
        except (OSError, BrokerUnavailableError) as exc:
            with self._lock:
                self._endpoint = None
            if not allow_launch:
                raise BrokerUnavailableError(f"Process broker request failed: {exc}") from exc
            endpoint = self.ensure_endpoint(verify_cached=True)
            try:
                reply = self._raw_rpc(endpoint, payload, timeout=timeout)
            except (OSError, BrokerUnavailableError) as retry_exc:
                with self._lock:
                    self._endpoint = None
                raise BrokerUnavailableError(f"Process broker request failed: {retry_exc}") from retry_exc
        return self._decode_reply(reply)

    def ping(self) -> dict[str, Any]:
        return self._call({"op": "ping"}, timeout=3.0, allow_launch=self._auto_launch, allow_draining=True)

    def list_processes(self) -> list[dict[str, Any]]:
        reply = self._call({"op": "list"}, allow_launch=self._auto_launch, allow_draining=True)
        processes = reply.get("processes")
        if not isinstance(processes, list):
            raise BrokerError("Broker list response missing processes list.")
        return processes

    def inspect(self, *, process_id: str = "", process_key: str = "") -> dict[str, Any] | None:
        reply = self._call(
            {"op": "inspect", "process_id": process_id, "process_key": process_key},
            allow_launch=self._auto_launch,
            allow_draining=not self._auto_launch,
        )
        if "process" not in reply:
            raise BrokerError("Broker inspect response missing 'process' field.")
        info = reply["process"]
        if info is None:
            return None
        if not isinstance(info, dict):
            raise BrokerError("Broker inspect response 'process' field must be an object or null.")
        return info

    def spawn(
        self,
        *,
        process_key: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str] | None = None,
        signature: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        reply = self._call(
            {
                "op": "spawn",
                "process_key": process_key,
                "argv": list(argv),
                "cwd": cwd,
                "env": dict(env) if env is not None else None,
                "signature": signature,
                "metadata": dict(metadata or {}),
            },
            timeout=15.0,
        )
        info = reply.get("process")
        if not isinstance(info, dict):
            raise BrokerError("Broker spawn response missing process summary.")
        return info

    def claim_writer(
        self,
        *,
        process_id: str = "",
        process_key: str = "",
        expected_generation: int | None = None,
        claim_id: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": "claim_writer", "process_id": process_id, "process_key": process_key}
        if expected_generation is not None:
            payload["expected_generation"] = int(expected_generation)
        if claim_id:
            payload["claim_id"] = str(claim_id)
        reply = self._call(payload, allow_launch=False)
        info = reply.get("process")
        if not isinstance(info, dict):
            raise BrokerError("Broker claim_writer response missing process summary.")
        return info

    def set_metadata(
        self,
        *,
        process_id: str = "",
        process_key: str = "",
        metadata: dict[str, Any],
        merge: bool = True,
        writer_generation: int,
    ) -> dict[str, Any]:
        reply = self._call(
            {
                "op": "set_metadata",
                "process_id": process_id,
                "process_key": process_key,
                "metadata": dict(metadata),
                "merge": bool(merge),
                "writer_generation": int(writer_generation),
            },
            allow_launch=False,
        )
        info = reply.get("process")
        if not isinstance(info, dict):
            raise BrokerCommitUncertainError("Broker set_metadata response missing process object.")
        return info

    def send_rpc(
        self,
        *,
        process_id: str,
        request_id: int,
        method: str,
        data: str,
        writer_generation: int,
    ) -> dict[str, Any]:
        reply = self._call(
            {
                "op": "send_rpc",
                "process_id": process_id,
                "request_id": int(request_id),
                "method": str(method or ""),
                "data": data,
                "writer_generation": int(writer_generation),
            },
            allow_launch=False,
        )
        info = reply.get("process")
        if not isinstance(info, dict):
            raise BrokerCommitUncertainError("Broker send_rpc response missing process object.")
        return info

    def commit_rpc(
        self,
        *,
        process_id: str,
        completed_ids: list[int],
        applied_seq: int | None = None,
        state_version: int | None = None,
        state_snapshot_id: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
        writer_generation: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "commit_rpc",
            "process_id": process_id,
            "completed_ids": [int(x) for x in completed_ids],
            "applied_seq": applied_seq,
            "writer_generation": int(writer_generation),
        }
        if state_version is not None:
            payload["state_version"] = int(state_version)
        if state_snapshot_id is not None:
            payload["state_snapshot_id"] = str(state_snapshot_id)
        if metadata_patch is not None:
            payload["metadata_patch"] = dict(metadata_patch)
        reply = self._call(payload, allow_launch=False)
        info = reply.get("process")
        if not isinstance(info, dict):
            raise BrokerCommitUncertainError("Broker commit_rpc response missing process object.")
        return info

    def complete_rpc(
        self,
        *,
        process_id: str,
        request_id: int,
        applied_seq: int | None = None,
        writer_generation: int,
    ) -> dict[str, Any]:
        reply = self._call(
            {
                "op": "complete_rpc",
                "process_id": process_id,
                "request_id": int(request_id),
                "applied_seq": applied_seq,
                "writer_generation": int(writer_generation),
            },
            allow_launch=False,
        )
        return reply["process"]

    def ack_seq(
        self,
        *,
        process_id: str,
        applied_seq: int,
        state_version: int | None = None,
        state_snapshot_id: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
        writer_generation: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "ack_seq",
            "process_id": process_id,
            "applied_seq": int(applied_seq),
            "writer_generation": int(writer_generation),
        }
        if state_version is not None:
            payload["state_version"] = int(state_version)
        if state_snapshot_id is not None:
            payload["state_snapshot_id"] = str(state_snapshot_id)
        if metadata_patch is not None:
            payload["metadata_patch"] = dict(metadata_patch)
        reply = self._call(payload, allow_launch=False)
        info = reply.get("process")
        if not isinstance(info, dict):
            raise BrokerCommitUncertainError("Broker ack_seq response missing process object.")
        return info

    def write(self, data: str, *, process_id: str = "", process_key: str = "", writer_generation: int) -> None:
        self._call(
            {
                "op": "write",
                "process_id": process_id,
                "process_key": process_key,
                "data": data,
                "writer_generation": int(writer_generation),
            },
            allow_launch=False,
        )

    def subscribe(
        self,
        *,
        process_id: str = "",
        process_key: str = "",
        after_seq: int = 0,
        writer_generation: int | None = None,
    ) -> ProcessSubscription:
        endpoint = self.peek_endpoint()
        if endpoint is None:
            raise BrokerUnavailableError(f"Process broker is not running for {self.workspace_root}")
        sock = socket.create_connection((endpoint.host, endpoint.port), timeout=_DEFAULT_TIMEOUT)
        try:
            sock.settimeout(_DEFAULT_TIMEOUT)
            req: dict[str, Any] = {
                "token": endpoint.token,
                "op": "subscribe",
                "process_id": process_id,
                "process_key": process_key,
                "after_seq": int(after_seq),
            }
            if writer_generation is not None:
                req["writer_generation"] = int(writer_generation)
            send_frame(sock, req)
            buf = bytearray()
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > MAX_WIRE_FRAME_BYTES:
                    raise BrokerError("Broker subscribe header exceeds maximum frame size.")
            newline_index = buf.find(b"\n")
            if newline_index < 0:
                raise BrokerError("Failed to subscribe to broker process (EOF before header).")
            header_raw = bytes(buf[: newline_index + 1])
            leftover = bytes(buf[newline_index + 1 :])
            header = json.loads(header_raw.decode("utf-8", errors="strict"))
            self._decode_reply(header)
            if header.get("subscribed") is not True:
                raise BrokerCommitUncertainError("Broker subscribe header missing subscribed=True.")
            info = header.get("process")
            if not isinstance(info, dict):
                raise BrokerCommitUncertainError("Broker subscribe response missing process summary.")
            return ProcessSubscription(sock, leftover, process_info=info, gap=header.get("gap"))
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def close_process(
        self,
        *,
        process_id: str = "",
        process_key: str = "",
        graceful_timeout: float = 3.0,
        writer_generation: int | None = None,
        force_admin: bool = False,
        require_idle: bool = False,
        require_unattached: bool = False,
    ) -> bool:
        endpoint = self.peek_endpoint(allow_draining=bool(force_admin))
        if endpoint is None:
            return False
        payload: dict[str, Any] = {
            "op": "close",
            "process_id": process_id,
            "process_key": process_key,
            "graceful_timeout": float(graceful_timeout),
            "force_admin": bool(force_admin),
            "require_idle": bool(require_idle),
            "require_unattached": bool(require_unattached),
        }
        if writer_generation is not None:
            payload["writer_generation"] = int(writer_generation)
        reply = self._decode_reply(
            self._raw_rpc(endpoint, payload, timeout=max(15.0, float(graceful_timeout) + 12.0))
        )
        return bool(reply.get("closed"))

    def close_matching_installation(self, installation: str, *, graceful_timeout: float = 3.0) -> list[str]:
        endpoint = self.peek_endpoint(allow_draining=True)
        if endpoint is None:
            return []
        reply = self._decode_reply(
            self._raw_rpc(
                endpoint,
                {
                    "op": "close_matching",
                    "installation": str(installation or ""),
                    "graceful_timeout": float(graceful_timeout),
                },
                timeout=max(20.0, float(graceful_timeout) + 15.0),
            )
        )
        closed_ids = reply.get("closed_ids")
        return list(closed_ids) if isinstance(closed_ids, list) else []

    def shutdown_broker(self, *, timeout: float = 20.0) -> bool:
        with self._lock:
            endpoint = self._endpoint or self._read_disk_endpoint()
        if endpoint is None or not self._ping_endpoint(endpoint, allow_draining=True):
            return False
        broker_pid = endpoint.pid
        reply = self._raw_rpc(endpoint, {"op": "shutdown"}, timeout=max(10.0, timeout))
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            raise BrokerError(f"Broker shutdown reported errors: {reply.get('error') or reply.get('errors') if isinstance(reply, dict) else reply!r}")
        lock_path = broker_lock_path(self.workspace_root)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not pid_alive(broker_pid) and not self._ping_endpoint(endpoint, allow_draining=True):
                try:
                    with interprocess_file_lock(lock_path, blocking=False):
                        pass
                except LockBusyError:
                    time.sleep(0.05)
                    continue
                with self._lock:
                    self._endpoint = None
                return True
            time.sleep(0.05)
        raise BrokerError(f"Timed out waiting for process broker PID {broker_pid} to exit and release lock.")
