"""Streaming subscription client for a single Process Broker managed child."""
from __future__ import annotations

import json
import socket
import threading
from typing import Any

from .protocol import BrokerError, MAX_WIRE_FRAME_BYTES


class ProcessSubscription:
    """Streaming stdout/eof subscription bound to one Process Broker child."""

    def __init__(
        self,
        sock: socket.socket,
        initial_buffer: bytes,
        *,
        process_info: dict[str, Any],
        gap: dict[str, Any] | None = None,
    ) -> None:
        self._sock = sock
        self._sock.settimeout(0.2)
        self._buffer = bytearray(initial_buffer)
        self.process_info = process_info
        self.gap = gap
        self._closed = threading.Event()

    def _pop_buffered_line(self) -> dict[str, Any] | None:
        newline_index = self._buffer.find(b"\n")
        if newline_index < 0:
            return None
        raw = bytes(self._buffer[: newline_index + 1])
        del self._buffer[: newline_index + 1]
        if len(raw) > MAX_WIRE_FRAME_BYTES:
            raise BrokerError(f"Broker wire frame exceeds {MAX_WIRE_FRAME_BYTES} bytes.")
        value = json.loads(raw.decode("utf-8", errors="strict"))
        if not isinstance(value, dict):
            raise BrokerError("Broker wire frame must decode to a JSON object.")
        return value

    def next_event(self) -> dict[str, Any] | None:
        while not self._closed.is_set():
            parsed = self._pop_buffered_line()
            if parsed is not None:
                return parsed
            if len(self._buffer) > MAX_WIRE_FRAME_BYTES:
                raise BrokerError(f"Broker wire frame exceeds {MAX_WIRE_FRAME_BYTES} bytes.")
            try:
                chunk = self._sock.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                if self._closed.is_set():
                    return None
                raise
            if not chunk:
                return self._pop_buffered_line()
            self._buffer.extend(chunk)
        return None

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass
