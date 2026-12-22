"""Restart-window reconnect and strict stale-session recovery for StdioMcpBridge."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from src.providers.curl_transport import CurlHttpError, CurlTransportError
from src.providers.curl_types import CurlNetworkError

DEFAULT_RECONNECT_TIMEOUT_SEC = 20.0
RECONNECT_POLL_INTERVAL_SEC = 0.4
_IDEMPOTENT_RPC_METHODS = frozenset({
    "initialize",
    "notifications/initialized",
    "tools/list",
    "resources/list",
    "prompts/list",
    "ping",
})
_EXACT_STALE_SESSION_MESSAGES_BY_STATUS: dict[int, frozenset[str]] = {
    404: frozenset({
        "session not found",
        "not found: invalid or expired session id",
    }),
    400: frozenset({
        "bad request: no valid session id provided",
        "bad request: missing session id",
    }),
}


class McpProtocolValidationError(RuntimeError):
    """Raised when an MCP initialize response fails strict JSON-RPC validation (non-retryable)."""


def is_loopback_endpoint(url: str) -> bool:
    host = (urlsplit(str(url or "")).hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def default_reconnect_timeout_sec() -> float:
    raw = str(os.environ.get("AGENTPARK_MCP_RECONNECT_SEC") or "").strip()
    if raw:
        return max(0.0, float(raw))
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return 0.0
    return DEFAULT_RECONNECT_TIMEOUT_SEC


def can_safely_retry_transport(exc: CurlTransportError, *, method: str) -> bool:
    if isinstance(exc, CurlNetworkError) and exc.unsent:
        return True
    return method in _IDEMPOTENT_RPC_METHODS


def is_stale_mcp_session_error(exc: CurlHttpError, *, caller_request_id: Any) -> bool:
    """Return True ONLY when the HTTP response proves MCP session middleware rejected the request pre-dispatch."""
    status = getattr(exc, "status_code", None)
    allowed_messages = _EXACT_STALE_SESSION_MESSAGES_BY_STATUS.get(status)
    if not allowed_messages:
        return False
    raw = getattr(exc, "content", b"")
    body = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else ""
    if not body:
        return False
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return False
    if not isinstance(parsed, dict):
        return False
    if parsed.get("jsonrpc") != "2.0":
        return False
    # MCP streamable HTTP middleware emits id="server-error" before request dispatch.
    resp_id = parsed.get("id")
    if resp_id != "server-error":
        return False
    if caller_request_id is not None and resp_id == caller_request_id:
        return False
    err = parsed.get("error")
    if not isinstance(err, dict):
        return False
    if err.get("code") != -32600:
        return False
    msg = str(err.get("message") or "").strip().lower()
    return msg in allowed_messages


def validate_initialize_reply(response, *, expected_id: Any, extract_sse: Callable[[str], list[str]], response_header: Callable[[dict[str, str], str], str]) -> None:
    text = response.content.decode("utf-8", errors="replace").strip()
    if not text:
        raise McpProtocolValidationError("MCP initialize returned an empty body during session recovery.")
    content_type = response_header(response.headers, "content-type").lower()
    try:
        if "text/event-stream" in content_type or text.startswith("data:") or "\ndata:" in text:
            frames = extract_sse(text)
            if not frames:
                raise McpProtocolValidationError("MCP initialize SSE stream contained no JSON-RPC frames.")
            payload = json.loads(frames[0])
        else:
            payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise McpProtocolValidationError(f"MCP initialize returned invalid JSON during session recovery: {exc}") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("jsonrpc") != "2.0"
        or payload.get("id") != expected_id
        or "error" in payload
        or not isinstance(payload.get("result"), dict)
    ):
        raise McpProtocolValidationError(f"MCP initialize failed during session recovery: {payload!r}")


def post_with_recovery(
    bridge,
    line: str,
    *,
    method: str,
    request_id: Any,
    extract_sse: Callable[[str], list[str]],
    response_header: Callable[[dict[str, str], str], str],
):
    """Phased, strictly bounded recovery: (1) send/retry unsent -> (2) at most one re-init -> (3) at most one replay."""
    can_retry = bridge.reconnect_timeout_sec > 0 and is_loopback_endpoint(bridge.endpoint)
    if not can_retry:
        return bridge._send_once(line)

    deadline = time.monotonic() + bridge.reconnect_timeout_sec
    needs_reinit = False
    retrying = False

    # Phase 1: Initial send (with bounded retry ONLY on provably unsent or idempotent transport failure).
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 and (needs_reinit or retrying):
            raise CurlTransportError("MCP bridge reconnect budget exhausted.")
        attempt_timeout = min(bridge.timeout_sec, remaining) if (needs_reinit or retrying) else bridge.timeout_sec
        try:
            if not needs_reinit:
                return bridge._send_once(line, timeout_sec=attempt_timeout)
            break
        except CurlHttpError as exc:
            if (
                bridge.session_id
                and method not in {"initialize", "notifications/initialized"}
                and bridge._init_line
                and is_stale_mcp_session_error(exc, caller_request_id=request_id)
            ):
                needs_reinit = True
                break
            raise
        except CurlTransportError as exc:
            if not can_safely_retry_transport(exc, method=method) or time.monotonic() >= deadline:
                raise
            retrying = True
            needs_reinit = method not in {"initialize", "notifications/initialized"} and bool(bridge._init_line)
            bridge._refresh_local_endpoint()
            sleep_for = min(RECONNECT_POLL_INTERVAL_SEC, max(0.02, deadline - time.monotonic()))
            time.sleep(sleep_for)
            if not needs_reinit:
                continue
            break

    # Phase 2: Re-initialize MCP session AT MOST ONCE (HTTP errors here fail immediately, never loop).
    init_req = json.loads(bridge._init_line)
    init_expected_id = init_req.get("id")
    new_session = ""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CurlTransportError("MCP bridge reconnect budget exhausted before initialize.")
        attempt_timeout = min(bridge.timeout_sec, remaining)
        try:
            bridge._refresh_local_endpoint()
            init_resp = bridge._send_once(bridge._init_line, session_id="", timeout_sec=attempt_timeout)
            validate_initialize_reply(
                init_resp,
                expected_id=init_expected_id,
                extract_sse=extract_sse,
                response_header=response_header,
            )
            new_session = response_header(init_resp.headers, "mcp-session-id")
            break
        except (CurlHttpError, McpProtocolValidationError):
            raise
        except CurlTransportError as exc:
            if not can_safely_retry_transport(exc, method="initialize") or time.monotonic() >= deadline:
                raise
            sleep_for = min(RECONNECT_POLL_INTERVAL_SEC, max(0.0, deadline - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)

    if bridge._initialized_notification_line:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CurlTransportError("MCP bridge reconnect budget exhausted before notifications/initialized.")
        bridge._send_once(
            bridge._initialized_notification_line,
            session_id=new_session,
            timeout_sec=min(bridge.timeout_sec, remaining),
        )
    bridge.session_id = new_session

    # Phase 3: Replay original request ONCE against the freshly negotiated session (no further stale-session loop).
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CurlTransportError("MCP bridge reconnect budget exhausted before replaying request.")
    return bridge._send_once(line, session_id=new_session, timeout_sec=min(bridge.timeout_sec, remaining))
