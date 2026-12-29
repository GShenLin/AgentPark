from __future__ import annotations

import json
import struct
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from enum import IntEnum
from typing import Any
from urllib.parse import urlsplit, urlunsplit


PROTOCOL_VERSION = 2
CAPABILITY_CHECKED_BINARY_FILE_READ = "checked_binary_file_read"
PROTOCOL_CAPABILITIES = frozenset({CAPABILITY_CHECKED_BINARY_FILE_READ})

BINARY_TRANSFER_CHANNEL = "agentpark.file.v1"
FRAME_MAGIC = b"APBF"
FRAME_VERSION = 1
HEADER_STRUCT = struct.Struct("!4sBB16sII")
HEADER_BYTES = HEADER_STRUCT.size
DEFAULT_CHUNK_BYTES = 65_536
MAX_CHUNK_BYTES = 256 * 1024
DEFAULT_WINDOW_CHUNKS = 16
MAX_WINDOW_CHUNKS = 256
DEFAULT_MAX_FILE_BYTES = 512 * 1024 * 1024


class ProtocolError(ValueError):
    """Raised when a remote protocol payload violates its declared contract."""


@dataclass(frozen=True)
class RemoteTask:
    task_id: str
    tool_name: str
    arguments: dict[str, Any]
    working_path: str
    timeout_seconds: float

    @classmethod
    def from_poll_response(cls, payload: object) -> RemoteTask | None:
        root = require_object(payload, "poll response")
        if root.get("ok") is not True:
            raise ProtocolError("poll response did not report ok=true")
        task_payload = root.get("task")
        if task_payload is None:
            return None
        task = require_object(task_payload, "poll response task")
        task_id = require_non_empty_string(task.get("task_id"), "task.task_id")
        tool_name = require_non_empty_string(task.get("tool_name"), "task.tool_name")
        working_path = require_non_empty_string(task.get("working_path"), "task.working_path")
        arguments = require_object(task.get("arguments"), "task.arguments")
        timeout_seconds = require_positive_number(task.get("timeout_seconds"), "task.timeout_seconds")
        return cls(
            task_id=task_id,
            tool_name=tool_name,
            arguments=dict(arguments),
            working_path=working_path,
            timeout_seconds=timeout_seconds,
        )


def normalize_server_origin(value: object) -> str:
    text = require_non_empty_string(value, "server_url")
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ProtocolError("server_url must use http:// or https://")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ProtocolError("server_url must contain a valid host and no user credentials")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ProtocolError("server_url contains an invalid port") from exc
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ProtocolError("server_url must be an origin without a path, query, or fragment")
    scheme = parsed.scheme.lower()
    hostname = parsed.hostname.lower()
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    default_port = 80 if scheme == "http" else 443
    netloc = hostname if parsed.port in {None, default_port} else f"{hostname}:{parsed.port}"
    return urlunsplit((scheme, netloc, "", "", ""))


def require_object(value: object, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError(f"{field_name} must be a JSON object")
    return value


def require_non_empty_string(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError(f"{field_name} must be a non-empty string")
    return value.strip()


def require_positive_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError(f"{field_name} must be a positive number")
    number = float(value)
    if number <= 0:
        raise ProtocolError(f"{field_name} must be a positive number")
    return number


def decode_json_object(data: bytes | str, field_name: str) -> dict[str, Any]:
    try:
        if isinstance(data, bytes):
            decoded = data.decode("utf-8")
        else:
            decoded = str(data)
        payload = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"{field_name} must be a UTF-8 JSON object") from exc
    return require_object(payload, field_name)


def negotiate_capabilities(
    advertised: Iterable[str],
    requested: Iterable[str] | None = None,
) -> frozenset[str]:
    """Return the intersection of valid advertised capabilities and requested capabilities."""
    advertised_set = frozenset(item.strip() for item in advertised if isinstance(item, str) and item.strip())
    if requested is None:
        return advertised_set & PROTOCOL_CAPABILITIES
    requested_set = frozenset(item.strip() for item in requested if isinstance(item, str) and item.strip())
    return advertised_set & requested_set


def supports_checked_binary_file_read(capabilities: Iterable[str]) -> bool:
    """Return True if *capabilities* advertises native two-phase checked binary file read."""
    return CAPABILITY_CHECKED_BINARY_FILE_READ in negotiate_capabilities(capabilities)


class BinaryFrameFlags(IntEnum):
    DATA = 0x01
    EOF = 0x02
    ACK = 0x04
    CANCEL = 0x08
    ERROR = 0x10


_VALID_FRAME_FLAGS = frozenset(int(flag) for flag in BinaryFrameFlags)


@dataclass(frozen=True)
class BinaryFrameHeader:
    transfer_id: str
    seq: int
    flags: BinaryFrameFlags
    payload_len: int = 0
    version: int = FRAME_VERSION


@dataclass(frozen=True)
class CheckedFileMetadata:
    transfer_id: str
    resolved_path: str
    relative_path: str
    size_bytes: int
    sha256_preview_or_none: str | None
    mtime_ns: int
    read_only: bool
    follow_symlinks: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CheckedFileMetadata:
        if not isinstance(data, dict):
            raise ProtocolError("CheckedFileMetadata payload must be an object")
        preview = data.get("sha256_preview_or_none")
        return cls(
            transfer_id=normalize_transfer_id(data.get("transfer_id")),
            resolved_path=str(data["resolved_path"]),
            relative_path=str(data["relative_path"]),
            size_bytes=int(data["size_bytes"]),
            sha256_preview_or_none=None if preview is None else str(preview),
            mtime_ns=int(data["mtime_ns"]),
            read_only=bool(data["read_only"]),
            follow_symlinks=bool(data["follow_symlinks"]),
        )


@dataclass(frozen=True)
class TransferSummary:
    transfer_id: str
    bytes_transferred: int
    chunks_transferred: int
    sha256: str


def normalize_transfer_id(transfer_id: object) -> str:
    if not isinstance(transfer_id, str):
        raise ProtocolError("transfer_id must be a 32-hex UUID string")
    try:
        return uuid.UUID(transfer_id).hex
    except ValueError as exc:
        raise ProtocolError(f"Invalid transfer_id: {transfer_id!r}") from exc


def encode_binary_frame(header: BinaryFrameHeader, payload: bytes = b"") -> bytes:
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ProtocolError("Frame payload must be bytes")
    payload_bytes = bytes(payload)
    if header.version != FRAME_VERSION or int(header.flags) not in _VALID_FRAME_FLAGS:
        raise ProtocolError("Unsupported binary transfer frame version or flags")
    if not 0 <= header.seq <= 0xFFFFFFFF or len(payload_bytes) > MAX_CHUNK_BYTES:
        raise ProtocolError("Frame seq or payload length out of bounds")
    if header.payload_len not in (0, len(payload_bytes)):
        raise ProtocolError("Header payload_len does not match payload length")
    tid_bytes = uuid.UUID(normalize_transfer_id(header.transfer_id)).bytes
    return HEADER_STRUCT.pack(
        FRAME_MAGIC, header.version, int(header.flags), tid_bytes, header.seq, len(payload_bytes)
    ) + payload_bytes


def decode_binary_frame(raw: bytes | bytearray | memoryview) -> tuple[BinaryFrameHeader, bytes]:
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ProtocolError("Binary frame must be bytes")
    view = memoryview(raw)
    if len(view) < HEADER_BYTES:
        raise ProtocolError("Binary frame is shorter than header size")
    magic, version, flags_raw, tid_bytes, seq, payload_len = HEADER_STRUCT.unpack_from(view, 0)
    if magic != FRAME_MAGIC or version != FRAME_VERSION or flags_raw not in _VALID_FRAME_FLAGS:
        raise ProtocolError("Invalid binary transfer frame header")
    if payload_len > MAX_CHUNK_BYTES or len(view) - HEADER_BYTES != payload_len:
        raise ProtocolError("Binary frame payload length mismatch")
    header = BinaryFrameHeader(uuid.UUID(bytes=tid_bytes).hex, seq, BinaryFrameFlags(flags_raw), payload_len, version)
    return header, bytes(view[HEADER_BYTES:])
