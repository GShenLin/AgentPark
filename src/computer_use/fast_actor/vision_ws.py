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
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .vision_response import (
    VisualStreamError,
    explicit_event_error_code,
    explicit_event_http_status,
    extract_function_arguments,
    parse_stream_event,
)

_UNSUPPORTED_UPGRADE_CODES = frozenset({400, 404, 405, 426, 501})
_UNSET = object()


class ResponsesWebSocketSession:
    """Reuse one Responses WebSocket across turns to avoid per-turn TLS handshakes."""

    def __init__(self, *, open_timeout_sec: float = 10.0) -> None:
        self._lock = threading.Lock()
        self._open_timeout_sec = open_timeout_sec
        self._conn: Any = None
        self._url: str | None = None
        self._close_error: Exception | None = None
        self._close_error_owner: Any = _UNSET
        self._unowned_seq: int = 0
        self._last_owner: Any = _UNSET
        self.unavailable = False

    def _resolve_owner_unlocked(self, owner: Any) -> Any:
        return self._last_owner if owner is _UNSET else owner

    def retire_other_owners(self, active_owner: Any) -> None:
        """Release any unconsumed close error belonging to a superseded independent operation."""
        with self._lock:
            if self._close_error is not None and self._close_error_owner != active_owner:
                self._close_error = None
                self._close_error_owner = _UNSET

    def peek_close_error(self, *, owner: Any = _UNSET) -> Exception | None:
        """Non-consuming view of the unconsumed close error for the current or explicit owner."""
        with self._lock:
            target = self._resolve_owner_unlocked(owner)
            if target is _UNSET or self._close_error_owner != target:
                return None
            return self._close_error

    @property
    def last_close_error(self) -> Exception | None:
        return self.peek_close_error()

    def _record_close_error_unlocked(self, owner: Any, exc: Exception) -> None:
        if self._close_error is not None and self._close_error_owner == owner:
            return
        self._close_error = exc
        self._close_error_owner = owner

    def _pop_close_error_unlocked(self, owner: Any = _UNSET) -> Exception | None:
        target = self._resolve_owner_unlocked(owner)
        if target is _UNSET or self._close_error_owner != target:
            return None
        err = self._close_error
        self._close_error = None
        self._close_error_owner = _UNSET
        return err

    def close(self, *, suppress_raise: bool = False, owner: Any = _UNSET) -> None:
        with self._lock:
            target = self._resolve_owner_unlocked(owner)
            pending = self._pop_close_error_unlocked(target)
            close_exc: Exception | None = None
            try:
                self._close_unlocked(suppress=False)
            except Exception as exc:
                close_exc = exc
            err = close_exc if close_exc is not None else pending
            if err is None:
                return
            if suppress_raise:
                self._record_close_error_unlocked(None if target is _UNSET else target, err)
                return
            raise err

    def consume_close_error(self, *, owner: Any = _UNSET) -> Exception | None:
        with self._lock:
            return self._pop_close_error_unlocked(owner)

    def _close_unlocked(self, *, suppress: bool = True, owner: Any = None) -> None:
        conn, self._conn = self._conn, None
        self._url = None
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                if not suppress:
                    raise
                self._record_close_error_unlocked(owner, exc)

    def _ensure_connection(self, *, http_url: str, headers: dict[str, str], owner: Any = None) -> Any:
        ws_url = responses_websocket_url(http_url)
        if self._conn is not None and self._url == ws_url:
            return self._conn
        self._close_unlocked(owner=owner)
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
            try:
                status_code = exc.status_code
                status_err: Exception | None = None
            except Exception as err:
                status_code = None
                status_err = err
            if status_err is None and type(status_code) is int and status_code in _UNSUPPORTED_UPGRADE_CODES:
                self.unavailable = True
                raise ResponsesWebSocketUnavailable(f'WebSocket upgrade unsupported (HTTP {status_code}).') from exc
            try:
                object.__setattr__(exc, '_ws_handshake_status', (status_code, status_err))
            except Exception:
                pass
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
        owner: Any = None,
    ) -> tuple[str, dict[str, Any]]:
        """Send one response.create over the persistent socket and return (arguments, metrics)."""
        with self._lock:
            if owner is None:
                self._unowned_seq += 1
                effective_owner: Any = ('_session_req', self._unowned_seq)
            else:
                effective_owner = owner
            if self._close_error is not None and self._close_error_owner != effective_owner:
                self._close_error = None
                self._close_error_owner = _UNSET
            self._last_owner = effective_owner
            raise_if_cancel_requested(cancel)
            started = time.perf_counter()
            conn = self._ensure_connection(http_url=http_url, headers=headers, owner=effective_owner)
            ws_payload = {'type': 'response.create', **payload}
            ws_payload.pop('stream', None)
            encoded_payload = json.dumps(ws_payload, ensure_ascii=False)
            try:
                raise_if_cancel_requested(cancel)
            except CancellationRequested:
                self._close_unlocked(owner=effective_owner)
                raise
            try:
                conn.send(encoded_payload)
            except Exception as exc:
                self._close_unlocked(owner=effective_owner)
                raise OpenAITransportError(f'failed to send websocket visual request: {exc}', retry_scope='request') from exc

            deadline = time.perf_counter() + timeout_sec
            first_event_ms: int | None = None
            completed_output: list[dict[str, Any]] | None = None
            try:
                while True:
                    raise_if_cancel_requested(cancel)
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        self._close_unlocked(owner=effective_owner)
                        raise OpenAITransportError(f'websocket visual request timed out after {timeout_sec}s')
                    try:
                        raw = conn.recv(timeout=min(0.25, remaining))
                    except TimeoutError:
                        continue
                    except Exception as exc:
                        self._close_unlocked(owner=effective_owner)
                        raise OpenAITransportError(f'websocket visual receive failed: {exc}') from exc
                    raise_if_cancel_requested(cancel)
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
                            self._close_unlocked(owner=effective_owner)
                            err = OpenAIHttpError(status_code, message, provider_code=provider_code)
                            err._explicit_http_status = explicit_event_http_status(parsed)
                            err._explicit_error_code = explicit_event_error_code(parsed)
                            err._from_ws_event = True
                            raise err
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
                    self._close_unlocked(owner=effective_owner)
                raise

            arguments = extract_function_arguments(completed_output, function_name)
            total_ms = round((time.perf_counter() - started) * 1000)
            metrics = {
                'transport_kind': 'websocket',
                'transport_ms': first_event_ms if first_event_ms is not None else total_ms,
                'inference_ms': total_ms,
            }
            return arguments, metrics
