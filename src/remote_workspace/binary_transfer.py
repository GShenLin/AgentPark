"""Two-phase checked native binary file streaming with sliding-window flow control."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
import stat
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import BinaryIO

from .no_follow import open_confined_regular_file
from .protocol import (
    BINARY_TRANSFER_CHANNEL, BinaryFrameFlags, BinaryFrameHeader, CheckedFileMetadata,
    DEFAULT_CHUNK_BYTES, DEFAULT_MAX_FILE_BYTES, DEFAULT_WINDOW_CHUNKS, FRAME_MAGIC,
    FRAME_VERSION, HEADER_BYTES, HEADER_STRUCT, MAX_CHUNK_BYTES, MAX_WINDOW_CHUNKS,
    ProtocolError, TransferSummary, decode_binary_frame, encode_binary_frame, normalize_transfer_id,
)

MAX_PENDING_PREPARED_TRANSFERS = 64
_EOF_ACK_SEQ = 0xFFFFFFFF


class BinaryTransferError(RuntimeError): pass
class BinaryTransferProtocolError(BinaryTransferError): pass
class BinaryTransferIntegrityError(BinaryTransferError): pass
class BinaryTransferCancelledError(BinaryTransferError): pass
class FileTooLargeError(BinaryTransferError): pass


class CheckedFileHandle:
    """Pinned Phase-1 file handle awaiting Phase-2 authorization and streaming."""

    def __init__(self, metadata: CheckedFileMetadata, stream: BinaryIO) -> None:
        self.metadata, self.stream, self._closed = metadata, stream, False

    @property
    def closed(self) -> bool:
        return self._closed or self.stream.closed

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.stream.close()

    def __enter__(self) -> CheckedFileHandle: return self
    def __exit__(self, exc_type, exc, tb) -> None: self.close()


class CheckedTransferRegistry:
    """Bounded thread-safe registry holding Phase-1 handles until authorized or rejected."""

    def __init__(self, *, max_pending: int = MAX_PENDING_PREPARED_TRANSFERS, ttl_seconds: float = 300.0) -> None:
        if isinstance(max_pending, bool) or not isinstance(max_pending, int) or max_pending < 1:
            raise ValueError("max_pending must be a positive integer")
        self._max_pending = max_pending
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._handles: dict[str, tuple[CheckedFileHandle, float]] = {}

    def _evict_expired_locked(self, now: float) -> list[CheckedFileHandle]:
        return [self._handles.pop(tid)[0] for tid in [k for k, (_, exp) in self._handles.items() if exp <= now]]

    @staticmethod
    def _close_handles(handles: list[CheckedFileHandle]) -> None:
        for item in handles:
            item.close()

    def register(self, handle: CheckedFileHandle) -> None:
        now = time.monotonic()
        with self._lock:
            expired = self._evict_expired_locked(now)
            if len(self._handles) >= self._max_pending:
                handle.close()
                err: Exception = BinaryTransferError("Too many pending checked file transfers awaiting authorization.")
            elif handle.metadata.transfer_id in self._handles:
                handle.close()
                err = BinaryTransferProtocolError(f"Duplicate transfer_id: {handle.metadata.transfer_id}")
            else:
                self._handles[handle.metadata.transfer_id] = (handle, now + self._ttl_seconds)
                err = None
        self._close_handles(expired)
        if err is not None:
            raise err

    def consume(self, transfer_id: str) -> CheckedFileHandle:
        try:
            normalized = normalize_transfer_id(transfer_id)
        except ProtocolError as exc:
            raise BinaryTransferProtocolError(str(exc)) from exc
        with self._lock:
            expired = self._evict_expired_locked(time.monotonic())
            entry = self._handles.pop(normalized, None)
        self._close_handles(expired)
        if entry is None or entry[0].closed:
            raise KeyError(f"Unknown or closed transfer_id: {normalized}")
        return entry[0]

    def reject(self, transfer_id: str) -> bool:
        try:
            normalized = normalize_transfer_id(transfer_id)
        except ProtocolError as exc:
            raise BinaryTransferProtocolError(str(exc)) from exc
        with self._lock:
            expired = self._evict_expired_locked(time.monotonic())
            entry = self._handles.pop(normalized, None)
        self._close_handles(expired)
        if entry is None:
            return False
        entry[0].close()
        return True

    def close_all(self) -> None:
        with self._lock:
            handles = [entry[0] for entry in self._handles.values()]
            self._handles.clear()
        self._close_handles(handles)


def _validate_window(chunk_bytes: int, window_chunks: int) -> tuple[int, int]:
    if isinstance(chunk_bytes, bool) or not isinstance(chunk_bytes, int) or not 1 <= chunk_bytes <= MAX_CHUNK_BYTES:
        raise ValueError(f"chunk_bytes must be in [1, {MAX_CHUNK_BYTES}]")
    if isinstance(window_chunks, bool) or not isinstance(window_chunks, int) or not 1 <= window_chunks <= MAX_WINDOW_CHUNKS:
        raise ValueError(f"window_chunks must be in [1, {MAX_WINDOW_CHUNKS}]")
    return chunk_bytes, window_chunks


def _decode_checked_frame(raw: bytes | bytearray | memoryview) -> tuple[BinaryFrameHeader, bytes]:
    try:
        return decode_binary_frame(raw)
    except ProtocolError as exc:
        raise BinaryTransferProtocolError(str(exc)) from exc


def open_checked_file_download(
    root: str | Path, path: str | Path, *, follow_symlinks: bool = False,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES, transfer_id: str | None = None, preview_bytes: int = 0,
) -> CheckedFileHandle:
    """Phase 1: confine, safely open without loading file into RAM, and return pinned handle + metadata."""
    for name, val in (("max_bytes", max_bytes), ("preview_bytes", preview_bytes)):
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    stream, info = open_confined_regular_file(root, path, follow_symlinks=follow_symlinks)
    try:
        size_bytes = int(info.size_bytes or 0)
        if size_bytes > max_bytes:
            raise FileTooLargeError(f"File size {size_bytes} exceeds max_bytes limit {max_bytes}: {info.relative_path}")
        sha256_preview: str | None = None
        if preview_bytes > 0:
            sample = stream.read(min(preview_bytes, DEFAULT_CHUNK_BYTES))
            stream.seek(0)
            sha256_preview = hashlib.sha256(sample).hexdigest()
        read_only = bool(info.st_mode is not None and (info.st_mode & stat.S_IWRITE) == 0) or not os.access(info.resolved_path, os.W_OK)
        normalized_tid = normalize_transfer_id(transfer_id) if transfer_id else uuid.uuid4().hex
        metadata = CheckedFileMetadata(
            transfer_id=normalized_tid, resolved_path=str(info.resolved_path), relative_path=info.relative_path,
            size_bytes=size_bytes, sha256_preview_or_none=sha256_preview, mtime_ns=int(info.mtime_ns or 0),
            read_only=read_only, follow_symlinks=follow_symlinks,
        )
        return CheckedFileHandle(metadata, stream)
    except BaseException:
        stream.close()
        raise


def prepare_checked_file_download(
    root: str | Path, path: str | Path, *, follow_symlinks: bool = False,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES, transfer_id: str | None = None, preview_bytes: int = 0,
    session_registry: CheckedTransferRegistry | None = None,
) -> CheckedFileMetadata:
    """Phase 1 metadata preparation; pins FD in *session_registry* when provided, else closes cleanly."""
    handle = open_checked_file_download(
        root, path, follow_symlinks=follow_symlinks, max_bytes=max_bytes,
        transfer_id=transfer_id, preview_bytes=preview_bytes,
    )
    if session_registry is not None:
        session_registry.register(handle)
        return handle.metadata
    try:
        return handle.metadata
    finally:
        handle.close()


async def _emit(send_frame: Callable[[bytes], Awaitable[None] | None], frame: bytes) -> None:
    result = send_frame(frame)
    if inspect.isawaitable(result):
        await result


async def _send_control(
    send_frame: Callable[[bytes], Awaitable[None] | None], transfer_id: str, flags: BinaryFrameFlags, text: str
) -> None:
    payload = text.encode("utf-8")[:1024]
    try:
        await _emit(send_frame, encode_binary_frame(BinaryFrameHeader(transfer_id, 0, flags, len(payload)), payload))
    except Exception:
        pass


async def _race(awaitable, *, cancel_event: asyncio.Event | None, failure_event: asyncio.Event | None, timeout: float, timeout_msg: str):
    op_task = asyncio.create_task(awaitable)
    tasks = [op_task]
    fail_task = asyncio.create_task(failure_event.wait()) if failure_event is not None else None
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
    for extra in (fail_task, cancel_task):
        if extra is not None:
            tasks.append(extra)
    try:
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            raise TimeoutError(timeout_msg)
        if fail_task is not None and fail_task in done:
            return ("failed", None)
        if cancel_task is not None and cancel_task in done:
            return ("cancelled", None)
        return ("ok", op_task.result())
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class BinaryFileStreamSender:
    """Phase 2 sender streaming raw binary chunks with sliding-window ACK flow control."""

    def __init__(
        self, metadata: CheckedFileMetadata, stream: BinaryIO, send_frame: Callable[[bytes], Awaitable[None] | None], *,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES, window_chunks: int = DEFAULT_WINDOW_CHUNKS, close_stream: bool = True,
    ) -> None:
        self.metadata = metadata
        self._stream = stream
        self._send_frame = send_frame
        self.chunk_bytes, self.window_chunks = _validate_window(chunk_bytes, window_chunks)
        self._close_stream = close_stream
        self._credit = asyncio.Semaphore(self.window_chunks)
        self._inflight: set[int] = set()
        self._eof_sent = False
        self._eof_acked = asyncio.Event()
        self._failed: Exception | None = None
        self._failure_event = asyncio.Event()

    def on_frame(self, raw_frame: bytes) -> None:
        try:
            header, payload = _decode_checked_frame(raw_frame)
            if header.transfer_id != self.metadata.transfer_id:
                raise BinaryTransferProtocolError("Control frame transfer_id mismatch")
            if header.flags == BinaryFrameFlags.ACK:
                if header.seq in self._inflight:
                    self._inflight.remove(header.seq)
                    self._credit.release()
                elif self._eof_sent and header.seq == _EOF_ACK_SEQ:
                    self._eof_acked.set()
                else:
                    raise BinaryTransferProtocolError(f"Unexpected ACK seq={header.seq}")
            elif header.flags == BinaryFrameFlags.CANCEL:
                self._fail(BinaryTransferCancelledError(payload.decode("utf-8", errors="replace").strip() or "Transfer cancelled by receiver"))
            elif header.flags == BinaryFrameFlags.ERROR:
                self._fail(BinaryTransferError(payload.decode("utf-8", errors="replace").strip() or "Transfer error from receiver"))
            else:
                raise BinaryTransferProtocolError(f"Sender received unexpected frame flags: {header.flags}")
        except Exception as exc:
            self._fail(exc)

    def _fail(self, exc: Exception) -> None:
        if self._failed is None:
            self._failed = exc
            self._failure_event.set()
            self._eof_acked.set()

    async def _wait(self, awaitable, *, cancel_event: asyncio.Event | None, timeout: float) -> None:
        status, _ = await _race(
            awaitable, cancel_event=cancel_event, failure_event=self._failure_event,
            timeout=timeout, timeout_msg="Timed out waiting for binary transfer flow-control ACK",
        )
        if self._failed is not None:
            raise self._failed
        if status == "cancelled":
            await _send_control(self._send_frame, self.metadata.transfer_id, BinaryFrameFlags.CANCEL, "Transfer cancelled by sender")
            raise BinaryTransferCancelledError("Binary file transfer cancelled")

    async def send_all(self, *, cancel_event: asyncio.Event | None = None, ack_timeout: float = 30.0) -> TransferSummary:
        hasher, seq, total_bytes = hashlib.sha256(), 0, 0
        try:
            while True:
                if self._failed is not None:
                    raise self._failed
                if cancel_event is not None and cancel_event.is_set():
                    await _send_control(self._send_frame, self.metadata.transfer_id, BinaryFrameFlags.CANCEL, "Transfer cancelled by sender")
                    raise BinaryTransferCancelledError("Binary file transfer cancelled")
                chunk = await asyncio.to_thread(self._stream.read, self.chunk_bytes)
                if not chunk:
                    break
                if total_bytes + len(chunk) > self.metadata.size_bytes:
                    await _send_control(self._send_frame, self.metadata.transfer_id, BinaryFrameFlags.ERROR, "Source file grew beyond authorized size")
                    raise BinaryTransferIntegrityError("Source file grew beyond Phase-1 authorized size")
                await self._wait(self._credit.acquire(), cancel_event=cancel_event, timeout=ack_timeout)
                hasher.update(chunk)
                self._inflight.add(seq)
                await _emit(self._send_frame, encode_binary_frame(BinaryFrameHeader(self.metadata.transfer_id, seq, BinaryFrameFlags.DATA, len(chunk)), chunk))
                seq += 1
                total_bytes += len(chunk)
            if total_bytes != self.metadata.size_bytes:
                await _send_control(self._send_frame, self.metadata.transfer_id, BinaryFrameFlags.ERROR, "Source file truncated compared to authorized size")
                raise BinaryTransferIntegrityError("Source file truncated compared to Phase-1 authorized size")
            digest = hasher.digest()
            self._eof_sent = True
            await _emit(self._send_frame, encode_binary_frame(BinaryFrameHeader(self.metadata.transfer_id, seq, BinaryFrameFlags.EOF, len(digest)), digest))
            await self._wait(self._eof_acked.wait(), cancel_event=cancel_event, timeout=ack_timeout)
            if self._inflight:
                raise BinaryTransferProtocolError("EOF acknowledged before all DATA chunks were acknowledged")
            return TransferSummary(self.metadata.transfer_id, total_bytes, seq, digest.hex())
        finally:
            if self._close_stream:
                self._stream.close()


class BinaryFileStreamReceiver:
    """Phase 2 receiver writing raw chunks to sink with sliding-window ACKs and SHA-256 verification."""

    def __init__(
        self, metadata: CheckedFileMetadata, sink: BinaryIO, send_frame: Callable[[bytes], Awaitable[None] | None], *,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES, window_chunks: int = DEFAULT_WINDOW_CHUNKS,
        expected_sha256: str | None = None, max_bytes: int | None = None,
    ) -> None:
        self.metadata = metadata
        self._sink = sink
        self._send_frame = send_frame
        self.chunk_bytes, self.window_chunks = _validate_window(chunk_bytes, window_chunks)
        self._expected_sha256 = expected_sha256.lower().strip() if expected_sha256 else None
        if max_bytes is not None and metadata.size_bytes > max_bytes:
            raise FileTooLargeError(
                f"File size {metadata.size_bytes} exceeds receiver max_bytes limit {max_bytes}: {metadata.relative_path}"
            )
        self._max_bytes = metadata.size_bytes if max_bytes is None else min(max_bytes, metadata.size_bytes)
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=self.window_chunks + 4)
        self._overflow = False

    def on_frame(self, raw_frame: bytes) -> None:
        try:
            self._queue.put_nowait(raw_frame)
        except asyncio.QueueFull:
            self._overflow = True

    async def _reject(self, exc_cls: type[BinaryTransferError], detail: str) -> None:
        await _send_control(self._send_frame, self.metadata.transfer_id, BinaryFrameFlags.ERROR, detail)
        raise exc_cls(detail)

    async def receive_all(self, *, cancel_event: asyncio.Event | None = None, frame_timeout: float = 30.0) -> TransferSummary:
        hasher, expected_seq, received_bytes = hashlib.sha256(), 0, 0
        while True:
            if self._overflow:
                await self._reject(BinaryTransferProtocolError, "Sender exceeded sliding window capacity")
            status, raw = await _race(
                self._queue.get(), cancel_event=cancel_event, failure_event=None,
                timeout=frame_timeout, timeout_msg="Timed out waiting for next binary transfer frame",
            )
            if status == "cancelled":
                await _send_control(self._send_frame, self.metadata.transfer_id, BinaryFrameFlags.CANCEL, "Transfer cancelled by receiver")
                raise BinaryTransferCancelledError("Binary file transfer cancelled")
            header, payload = _decode_checked_frame(raw)
            if header.transfer_id != self.metadata.transfer_id:
                await self._reject(BinaryTransferProtocolError, "Frame transfer_id mismatch")
            if header.flags == BinaryFrameFlags.DATA:
                if header.seq != expected_seq or not 0 < len(payload) <= self.chunk_bytes:
                    await self._reject(BinaryTransferProtocolError, f"Invalid DATA frame seq={header.seq}, expected={expected_seq}")
                if received_bytes + len(payload) > self._max_bytes:
                    await self._reject(BinaryTransferIntegrityError, "Incoming binary stream exceeded authorized byte limit")
                await asyncio.to_thread(self._sink.write, payload)
                hasher.update(payload)
                received_bytes += len(payload)
                expected_seq += 1
                await _emit(self._send_frame, encode_binary_frame(BinaryFrameHeader(self.metadata.transfer_id, header.seq, BinaryFrameFlags.ACK, 0)))
            elif header.flags == BinaryFrameFlags.EOF:
                if header.seq != expected_seq or received_bytes != self.metadata.size_bytes:
                    await self._reject(BinaryTransferIntegrityError, f"EOF mismatch: chunks={header.seq}/{expected_seq}, bytes={received_bytes}/{self.metadata.size_bytes}")
                if len(payload) != 32:
                    await self._reject(BinaryTransferProtocolError, "EOF frame must carry a 32-byte SHA-256 digest")
                digest = hasher.digest()
                if digest != payload or (self._expected_sha256 is not None and digest.hex() != self._expected_sha256):
                    await self._reject(BinaryTransferIntegrityError, "SHA-256 verification failed on received stream")
                await asyncio.to_thread(self._sink.flush)
                await _emit(self._send_frame, encode_binary_frame(BinaryFrameHeader(self.metadata.transfer_id, _EOF_ACK_SEQ, BinaryFrameFlags.ACK, 0)))
                return TransferSummary(self.metadata.transfer_id, received_bytes, expected_seq, digest.hex())
            elif header.flags == BinaryFrameFlags.CANCEL:
                raise BinaryTransferCancelledError(payload.decode("utf-8", errors="replace").strip() or "Transfer cancelled by sender")
            elif header.flags == BinaryFrameFlags.ERROR:
                raise BinaryTransferError(payload.decode("utf-8", errors="replace").strip() or "Transfer failed on sender")
            else:
                await self._reject(BinaryTransferProtocolError, f"Receiver got unexpected frame flags: {header.flags}")
