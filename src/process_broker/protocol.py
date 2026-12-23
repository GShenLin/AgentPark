"""Wire protocol and endpoint metadata contracts for the local Process Broker."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import socket
from typing import Any

BROKER_PROTOCOL_VERSION = 3
BROKER_STATE_FILENAME = "process-broker.json"
BROKER_LOCK_FILENAME = "process-broker.lock"
BROKER_LOG_FILENAME = "process-broker.log"
MAX_LINE_BYTES = 16 * 1024 * 1024
# JSON escaping + envelope metadata can expand a 16 MiB raw child line.
MAX_WIRE_FRAME_BYTES = 36 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
RESERVED_PROTOCOL_METADATA_KEYS = frozenset({
    "acp_sequence",
    "acp_last_seq",
    "acp_inflight_requests",
    "writer_generation",
})


class BrokerError(RuntimeError):
    """Base error raised for Process Broker protocol or runtime failures."""


class BrokerUnavailableError(BrokerError):
    """Raised when the local Process Broker is not running or unreachable."""


class BrokerConflictError(BrokerError):
    """Raised when spawning a process_key that already owns an active child."""


class BrokerStaleWriterError(BrokerError):
    """Raised when an outdated server generation attempts to write, mutate, or close a claimed child."""


class BrokerStreamDisconnectedError(BrokerError):
    """Raised when the Broker stdout subscription breaks while the remote child may still be alive."""


class BrokerBufferGapError(BrokerStreamDisconnectedError):
    """Raised when unacknowledged stdout events were evicted before reattach (irrecoverable on this child)."""


class BrokerProtocolMismatchError(BrokerError):
    """Raised when a running Process Broker uses an incompatible protocol version."""


class BrokerCommitUncertainError(BrokerError):
    """Raised when Broker commit acknowledgment is missing or inconsistent; preserve child and reconcile."""


@dataclass(frozen=True)
class BrokerEndpoint:
    protocol_version: int
    pid: int
    host: str
    port: int
    token: str
    workspace_root: str
    started_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": int(self.protocol_version),
            "pid": int(self.pid),
            "host": str(self.host),
            "port": int(self.port),
            "token": str(self.token),
            "workspace_root": os.path.abspath(self.workspace_root),
            "started_at": float(self.started_at),
        }

    @classmethod
    def from_dict(cls, data: object) -> "BrokerEndpoint":
        if not isinstance(data, dict):
            raise BrokerError("Process broker endpoint metadata must be a JSON object.")
        try:
            protocol_version = int(data["protocol_version"])
            pid = int(data["pid"])
            host = str(data["host"]).strip()
            port = int(data["port"])
            token = str(data["token"]).strip()
            workspace_root = os.path.abspath(str(data["workspace_root"]).strip())
            started_at = float(data["started_at"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BrokerError(f"Invalid process broker endpoint metadata: {exc}") from exc
        if host.lower() not in _LOOPBACK_HOSTS:
            raise BrokerError(f"Process broker endpoint host must be loopback, got {host!r}.")
        if protocol_version <= 0 or pid <= 0 or not (1 <= port <= 65535) or not token or not workspace_root:
            raise BrokerError("Process broker endpoint metadata has invalid field values.")
        return cls(
            protocol_version=protocol_version,
            pid=pid,
            host=host,
            port=port,
            token=token,
            workspace_root=workspace_root,
            started_at=started_at,
        )


def send_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise ValueError("Broker wire frame must be a JSON object.")
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > MAX_WIRE_FRAME_BYTES:
        raise ValueError(f"Broker wire frame exceeds {MAX_WIRE_FRAME_BYTES} bytes.")
    sock.sendall(encoded)


def read_frame(rfile) -> dict[str, Any] | None:
    raw = rfile.readline(MAX_WIRE_FRAME_BYTES + 1)
    if not raw:
        return None
    if len(raw) > MAX_WIRE_FRAME_BYTES:
        raise BrokerUnavailableError(f"Broker wire frame exceeds {MAX_WIRE_FRAME_BYTES} bytes.")
    if not raw.endswith(b"\n"):
        raise BrokerUnavailableError("Broker connection closed mid-frame (truncated response without newline).")
    try:
        line = raw.decode("utf-8", errors="strict")
        value = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokerUnavailableError(f"Broker returned corrupted or truncated wire frame: {exc}") from exc
    if not isinstance(value, dict):
        raise BrokerUnavailableError("Broker wire frame must decode to a JSON object.")
    return value


def broker_state_path(workspace_root: str) -> str:
    return os.path.join(os.path.abspath(workspace_root), ".runtime", BROKER_STATE_FILENAME)


def broker_lock_path(workspace_root: str) -> str:
    return os.path.join(os.path.abspath(workspace_root), ".runtime", BROKER_LOCK_FILENAME)


def broker_log_path(workspace_root: str) -> str:
    return os.path.join(os.path.abspath(workspace_root), ".runtime", BROKER_LOG_FILENAME)
