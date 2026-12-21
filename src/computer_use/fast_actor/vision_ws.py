"""Persistent OpenAI Responses WebSocket session for low-latency visual turns."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError
from src.providers.responses_websocket_handshake import (
    ResponsesWebSocketUnavailable,
    open_responses_websocket,
)
from src.providers.responses_websocket_transport import (
    RESPONSES_WEBSOCKET_BETA_HEADER_VALUE,
    parse_websocket_message,
    responses_websocket_url,
    websocket_error_message,
)
from src.runtime_cancellation import raise_if_cancel_requested
from .vision_response import VisualStreamError, extract_function_arguments, parse_stream_event

_UNSUPPORTED_UPGRADE_CODES = frozenset({400, 404, 405, 426, 501})


class ResponsesWebSocketSession:
    """Reuse one Responses WebSocket across turns to avoid per-turn TLS handshakes."""

    def __init__(self, *, open_timeout_sec: float = 10.0) -> None:
        self._lock = threading.Lock()
        self._open_timeout_sec = open_timeout_sec
        self._conn: Any = None
        self._url: str | None = None
        self.unavailable = False

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        conn, self._conn = self._conn, None
        self._url = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_connection(self, *, http_url: str, headers: dict[str, str]) -> Any:
        ws_url = responses_websocket_url(http_url)
        if self._conn is not None and self._url == ws_url:
            return self._conn
        self._close_unlocked()
        ws_headers = dict(headers)
        ws_headers['OpenAI-Beta'] = RESPONSES_WEBSOCKET_BETA_HEADER_VALUE
        ws_headers.pop('Accept', None)
        ws_headers.pop('Content-Type', None)
        try:
            conn = open_responses_websocket(
                url=ws_url,
                headers=ws_headers,
                open_timeout_seconds=self._open_timeout_sec,
                # The input lease joins visual workers for two seconds after cancellation.
                close_timeout_seconds=0.4,
            )
        except OpenAIHttpError as exc:
            if exc.status_code in _UNSUPPORTED_UPGRADE_CODES:
                self.unavailable = True
                raise ResponsesWebSocketUnavailable(f'WebSocket upgrade unsupported (HTTP {exc.status_code}).') from exc
            raise
        except ResponsesWebSocketUnavailable:
            self.unavailable = True
            raise
        self._conn = conn
        self._url = ws_url
        return conn

    def request_function(
        self,
        *,
        http_url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        function_name: str,
        timeout_sec: float,
        cancel: Any,
        on_delta: Callable[[str], None] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Send one response.create over the persistent socket and return (arguments, metrics)."""
        with self._lock:
            raise_if_cancel_requested(cancel)
            started = time.perf_counter()
            conn = self._ensure_connection(http_url=http_url, headers=headers)
            ws_payload = {'type': 'response.create', **payload}
            ws_payload.pop('stream', None)
            try:
                conn.send(json.dumps(ws_payload, ensure_ascii=False))
            except Exception as exc:
                self._close_unlocked()
                raise OpenAITransportError(f'failed to send websocket visual request: {exc}', retry_scope='request') from exc

            deadline = time.perf_counter() + timeout_sec
            first_event_ms: int | None = None
            completed_output: list[dict[str, Any]] | None = None
            try:
                while True:
                    raise_if_cancel_requested(cancel)
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        self._close_unlocked()
                        raise OpenAITransportError(f'websocket visual request timed out after {timeout_sec}s')
                    try:
                        raw = conn.recv(timeout=min(0.25, remaining))
                    except TimeoutError:
                        continue
                    except Exception as exc:
                        self._close_unlocked()
                        raise OpenAITransportError(f'websocket visual receive failed: {exc}') from exc
                    text = parse_websocket_message(raw)
                    if not text:
                        continue
                    if first_event_ms is None:
                        first_event_ms = round((time.perf_counter() - started) * 1000)
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        ws_err = websocket_error_message(parsed)
                        if ws_err is not None:
                            status_code, provider_code, message = ws_err
                            self._close_unlocked()
                            raise OpenAIHttpError(status_code, message, provider_code=provider_code)
                    delta, output = parse_stream_event(parsed, function_name)
                    if delta is not None and on_delta is not None:
                        on_delta(delta)
                    if output is not None:
                        if completed_output is not None:
                            raise VisualStreamError('Expected a single response.completed event.')
                        completed_output = output
                        break
            except BaseException:
                if completed_output is None:
                    self._close_unlocked()
                raise

            arguments = extract_function_arguments(completed_output, function_name)
            total_ms = round((time.perf_counter() - started) * 1000)
            metrics = {
                'transport_kind': 'websocket',
                'transport_ms': first_event_ms if first_event_ms is not None else total_ms,
                'inference_ms': total_ms,
            }
            return arguments, metrics
