"""Streaming drain, ID recovery, and bounded stdio transport for oversized MCP JSON-RPC replies.

Protects persistent stdio MCP transports against multi-megabyte single-line
responses: lines within ``max_line_bytes`` pass through unchanged, while
oversized lines are drained incrementally (up to ``max_recoverable_bytes``)
without retaining nested payloads in memory, synthesizing a JSON-RPC 2.0
internal error (-32603) for only the affected request ID.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

import anyio

DEFAULT_MAX_MCP_LINE_BYTES = 8 * 1024 * 1024  # 8 MiB
DEFAULT_MAX_RECOVERABLE_BYTES = 128 * 1024 * 1024  # 128 MiB
MAX_ENVELOPE_BYTES = 8192
MAX_JSON_DEPTH = 128
DEFAULT_DRAIN_CHUNK_BYTES = 64 * 1024

_NESTED_STRUCT_RE = re.compile(rb'["{}\[\]]')
_OPEN_BRACE, _CLOSE_BRACE = ord("{"), ord("}")
_OPEN_BRACKET, _CLOSE_BRACKET = ord("["), ord("]")
_QUOTE, _BACKSLASH = ord('"'), ord("\\")
_INVALID_ENVELOPE_MSG = "cannot identify oversized MCP response"


class OversizedReplyUnrecoverableError(RuntimeError):
    """Raised when an oversized MCP line cannot be safely drained or attributed to one request ID."""


def format_oversized_reply_message(limit_bytes: int) -> str:
    """Format a user-visible JSON-RPC error message describing the discarded oversized reply."""
    mib = 1024 * 1024
    if limit_bytes >= mib and limit_bytes % mib == 0:
        limit_text = f"{limit_bytes // mib} MiB"
    else:
        limit_text = f"{limit_bytes / mib:.2f} MiB ({limit_bytes} bytes)"
    return (
        f"MCP reply exceeded {limit_text} and was discarded. "
        "The tool may already have completed its action. Request less output."
    )


def resolve_positive_int_env(env_var: str, default: int) -> int:
    raw = str(os.environ.get(env_var) or "").strip()
    if not raw:
        return int(default)
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(f"{env_var} must be a positive integer, got {raw!r}") from exc
    if parsed <= 0:
        raise ValueError(f"{env_var} must be a positive integer, got {parsed}")
    return parsed


def resolve_max_mcp_line_bytes(
    env_var: str = "AGENTPARK_MCP_MAX_LINE_BYTES",
    default: int = DEFAULT_MAX_MCP_LINE_BYTES,
) -> int:
    return resolve_positive_int_env(env_var, default)


def resolve_max_recoverable_bytes(
    env_var: str = "AGENTPARK_MCP_MAX_RECOVERABLE_BYTES",
    default: int = DEFAULT_MAX_RECOVERABLE_BYTES,
) -> int:
    return resolve_positive_int_env(env_var, default)


class OversizedReplyScanner:
    """Incrementally collapses nested JSON values to recover only the outer JSON-RPC envelope."""

    def __init__(
        self,
        prefix: bytes = b"",
        *,
        max_recoverable_bytes: int = DEFAULT_MAX_RECOVERABLE_BYTES,
        max_envelope_bytes: int = MAX_ENVELOPE_BYTES,
        max_depth: int = MAX_JSON_DEPTH,
    ) -> None:
        if max_recoverable_bytes <= 0 or max_envelope_bytes <= 0 or max_depth <= 0:
            raise ValueError("OversizedReplyScanner limits must be positive integers")
        self._remaining = int(max_recoverable_bytes)
        self._max_envelope_bytes = int(max_envelope_bytes)
        self._max_depth = int(max_depth)
        self._envelope = bytearray()
        self._closers: list[int] = []
        self._quoted = False
        self._escaped = False
        if prefix:
            self.push(prefix)

    @property
    def remaining_budget(self) -> int:
        return self._remaining

    def push(self, chunk: bytes | bytearray | memoryview) -> None:
        """Scan an incoming byte chunk while keeping only depth <= 1 JSON tokens."""
        data = chunk if isinstance(chunk, (bytes, bytearray)) else bytes(chunk)
        n = len(data)
        if n > self._remaining:
            raise OversizedReplyUnrecoverableError("oversized MCP reply exceeded drain budget")
        self._remaining -= n
        if n == 0:
            return

        envelope, closers = self._envelope, self._closers
        max_envelope, max_depth = self._max_envelope_bytes, self._max_depth
        quoted, escaped = self._quoted, self._escaped
        pos = 0

        while pos < n:
            keep = len(closers) <= 1
            if not keep:
                if quoted:
                    if escaped:
                        escaped = False
                        pos += 1
                        continue
                    q_idx = data.find(_QUOTE, pos)
                    if q_idx == -1:
                        bs_idx = data.find(_BACKSLASH, pos)
                        if bs_idx == -1:
                            break
                        pos = bs_idx
                    else:
                        bs_idx = data.find(_BACKSLASH, pos, q_idx)
                        if bs_idx == -1:
                            quoted = False
                            pos = q_idx + 1
                            continue
                        pos = bs_idx
                    if pos + 1 < n:
                        pos += 2
                        continue
                    escaped = True
                    break
                match = _NESTED_STRUCT_RE.search(data, pos)
                if match is None:
                    break
                pos = match.start()

            byte = data[pos]
            pos += 1
            if quoted:
                if escaped:
                    escaped = False
                elif byte == _BACKSLASH:
                    escaped = True
                elif byte == _QUOTE:
                    quoted = False
            elif byte == _QUOTE:
                quoted = True
            elif byte == _OPEN_BRACE or byte == _OPEN_BRACKET:
                if len(closers) >= max_depth:
                    raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
                closers.append(_CLOSE_BRACE if byte == _OPEN_BRACE else _CLOSE_BRACKET)
            elif byte == _CLOSE_BRACE or byte == _CLOSE_BRACKET:
                if not closers or closers.pop() != byte:
                    raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
                keep = len(closers) <= 1

            if keep:
                if len(envelope) >= max_envelope:
                    raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
                envelope.append(byte)

        self._quoted, self._escaped = quoted, escaped

    def into_error_response(self, limit_bytes: int = DEFAULT_MAX_MCP_LINE_BYTES) -> dict[str, Any]:
        """Validate the collapsed outer envelope and synthesize a JSON-RPC 2.0 error dict."""
        if self._quoted or self._escaped or self._closers:
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
        trimmed = bytes(self._envelope).lstrip(b" \t\r\n")
        if not trimmed.startswith(b"{"):
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
        try:
            parsed = json.loads(trimmed.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG) from exc

        if not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0":
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
        # Reject any top-level "method" key (even null) so server requests cannot impersonate responses.
        if "method" in parsed:
            raise OversizedReplyUnrecoverableError("unexpected method in oversized MCP response")
        if "id" not in parsed:
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
        req_id = parsed["id"]
        if isinstance(req_id, bool) or not isinstance(req_id, (int, str)):
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)

        has_result, has_error = "result" in parsed, "error" in parsed
        if has_result == has_error:
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)
        if (has_error and not isinstance(parsed["error"], dict)) or (
            has_result and not isinstance(parsed["result"], (dict, list))
        ):
            raise OversizedReplyUnrecoverableError(_INVALID_ENVELOPE_MSG)

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": format_oversized_reply_message(int(limit_bytes))},
        }

    def into_error_line(self, limit_bytes: int = DEFAULT_MAX_MCP_LINE_BYTES) -> bytes:
        """Return the synthesized JSON-RPC 2.0 error response as a newline-terminated UTF-8 line."""
        payload = self.into_error_response(limit_bytes=limit_bytes)
        return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _encode_chunk(chunk: bytes | bytearray | str) -> bytes:
    if isinstance(chunk, bytes):
        return chunk
    return bytes(chunk) if isinstance(chunk, bytearray) else chunk.encode("utf-8")


def read_bounded_jsonrpc_line(
    stream: Any,
    *,
    max_line_bytes: int = DEFAULT_MAX_MCP_LINE_BYTES,
    max_recoverable_bytes: int = DEFAULT_MAX_RECOVERABLE_BYTES,
    chunk_size: int = DEFAULT_DRAIN_CHUNK_BYTES,
) -> tuple[bytes, bool]:
    """Read one JSON-RPC line from a sync binary/text stream without buffering > max_line_bytes."""
    if max_line_bytes <= 0 or max_recoverable_bytes <= 0:
        raise ValueError("line and drain limits must be positive integers")
    step = max(1024, int(chunk_size))
    buf = bytearray()
    scanner: OversizedReplyScanner | None = None

    while True:
        read_limit = min(step, max_line_bytes - len(buf) + 1) if scanner is None else step
        raw = stream.readline(read_limit)
        if not raw:
            if scanner is not None:
                raise OversizedReplyUnrecoverableError("unexpected EOF while draining oversized MCP reply")
            return (bytes(buf), False)
        piece = _encode_chunk(raw)
        has_nl = piece.endswith(b"\n")
        if scanner is not None:
            scanner.push(piece[:-1] if has_nl else piece)
            if has_nl:
                return (scanner.into_error_line(max_line_bytes), True)
            continue
        if len(buf) + len(piece) <= max_line_bytes:
            buf.extend(piece)
            if has_nl:
                return (bytes(buf), False)
            continue
        scanner = OversizedReplyScanner(bytes(buf), max_recoverable_bytes=max_recoverable_bytes)
        buf.clear()
        scanner.push(piece[:-1] if has_nl else piece)
        if has_nl:
            return (scanner.into_error_line(max_line_bytes), True)


class BoundedAsyncLineReader:
    """Stateful bounded line reader for anyio ByteReceiveStream or asyncio.StreamReader."""

    def __init__(
        self,
        stream: Any,
        *,
        max_line_bytes: int = DEFAULT_MAX_MCP_LINE_BYTES,
        max_recoverable_bytes: int = DEFAULT_MAX_RECOVERABLE_BYTES,
        chunk_size: int = DEFAULT_DRAIN_CHUNK_BYTES,
        pending: bytearray | None = None,
    ) -> None:
        if max_line_bytes <= 0 or max_recoverable_bytes <= 0:
            raise ValueError("line and drain limits must be positive integers")
        self.stream = stream
        self.max_line_bytes = int(max_line_bytes)
        self.max_recoverable_bytes = int(max_recoverable_bytes)
        self.chunk_size = max(1024, int(chunk_size))
        self._pending = pending if pending is not None else bytearray()

    async def _read_chunk(self) -> bytes:
        receive = getattr(self.stream, "receive", None)
        if callable(receive):
            try:
                return _encode_chunk(await receive(self.chunk_size))
            except anyio.EndOfStream:
                return b""
        if isinstance(self.stream, asyncio.StreamReader):
            stream_limit = getattr(self.stream, "_limit", self.chunk_size)
            if isinstance(stream_limit, int) and stream_limit <= self.max_line_bytes:
                try:
                    return await self.stream.readuntil(b"\n")
                except asyncio.LimitOverrunError as exc:
                    return await self.stream.readexactly(exc.consumed)
                except asyncio.IncompleteReadError as exc:
                    return exc.partial
            return await self.stream.read(self.chunk_size)
        read = getattr(self.stream, "read", None)
        if callable(read):
            chunk = await read(self.chunk_size)
            return _encode_chunk(chunk) if chunk else b""
        raise TypeError(f"Unsupported async stream type: {type(self.stream).__name__}")

    async def read_line(self) -> tuple[bytes, bool]:
        """Read one bounded JSON-RPC line asynchronously, draining oversized lines in place."""
        buf = bytearray()
        scanner: OversizedReplyScanner | None = None
        pending = self._pending

        while True:
            if not pending:
                chunk = await self._read_chunk()
                if not chunk:
                    if scanner is not None:
                        raise OversizedReplyUnrecoverableError("unexpected EOF while draining oversized MCP reply")
                    return (bytes(buf), False)
                pending.extend(chunk)

            nl_idx = pending.find(b"\n")
            if nl_idx != -1:
                piece = bytes(pending[: nl_idx + 1])
                del pending[: nl_idx + 1]
                if scanner is not None:
                    scanner.push(piece[:-1])
                    return (scanner.into_error_line(self.max_line_bytes), True)
                if len(buf) + len(piece) <= self.max_line_bytes:
                    buf.extend(piece)
                    return (bytes(buf), False)
                scanner = OversizedReplyScanner(bytes(buf), max_recoverable_bytes=self.max_recoverable_bytes)
                buf.clear()
                scanner.push(piece[:-1])
                return (scanner.into_error_line(self.max_line_bytes), True)

            piece = bytes(pending)
            pending.clear()
            if scanner is not None:
                scanner.push(piece)
            elif len(buf) + len(piece) <= self.max_line_bytes:
                buf.extend(piece)
            else:
                scanner = OversizedReplyScanner(bytes(buf), max_recoverable_bytes=self.max_recoverable_bytes)
                buf.clear()
                scanner.push(piece)


async def read_bounded_jsonrpc_line_async(
    stream: Any,
    *,
    max_line_bytes: int = DEFAULT_MAX_MCP_LINE_BYTES,
    max_recoverable_bytes: int = DEFAULT_MAX_RECOVERABLE_BYTES,
    chunk_size: int = DEFAULT_DRAIN_CHUNK_BYTES,
    pending: bytearray | None = None,
) -> tuple[bytes, bool]:
    """Read one JSON-RPC line asynchronously without buffering > max_line_bytes."""
    reader = BoundedAsyncLineReader(
        stream, max_line_bytes=max_line_bytes, max_recoverable_bytes=max_recoverable_bytes,
        chunk_size=chunk_size, pending=pending,
    )
    return await reader.read_line()


__all__ = [
    "BoundedAsyncLineReader", "DEFAULT_DRAIN_CHUNK_BYTES", "DEFAULT_MAX_MCP_LINE_BYTES",
    "DEFAULT_MAX_RECOVERABLE_BYTES", "MAX_ENVELOPE_BYTES", "MAX_JSON_DEPTH",
    "OversizedReplyScanner", "OversizedReplyUnrecoverableError",
    "format_oversized_reply_message", "read_bounded_jsonrpc_line", "read_bounded_jsonrpc_line_async",
    "resolve_max_mcp_line_bytes", "resolve_max_recoverable_bytes", "resolve_positive_int_env",
]
