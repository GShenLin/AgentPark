"""Python adapter bridging CurlHttpTransport to Android's native Java HTTP stack."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import threading
import time
from typing import Iterable
import uuid

from src.providers.curl_types import CurlResponse, CurlTransportError, CurlTransportTimeout
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested


def _coerce_bytes(raw) -> bytes:
    if raw is None:
        return b""
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, bytearray):
        return bytes(raw)
    if isinstance(raw, memoryview):
        return raw.tobytes()
    # Chaquopy jarray(jbyte) converts cleanly via bytes().
    return bytes(raw)


def _field(obj, name: str, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _watch_cancellation(cancel_events: tuple, on_cancel) -> threading.Event:
    done = threading.Event()
    active = [item for item in cancel_events if item is not None]
    if not active:
        return done

    def _watcher() -> None:
        while not done.is_set():
            try:
                for item in active:
                    raise_if_cancel_requested(item)
            except CancellationRequested:
                try:
                    on_cancel()
                finally:
                    return
            done.wait(0.05)

    threading.Thread(target=_watcher, name="android-http-cancel", daemon=True).start()
    return done


class AndroidHttpAdapter:
    """Implements PlatformHttpBackend on top of Java AndroidHttpBridge."""

    def __init__(self, java_bridge) -> None:
        self._bridge = java_bridge

    def request(
        self,
        *,
        url: str,
        method: str,
        headers: dict | None,
        body: bytes | None,
        timeout_sec: float,
        connect_timeout: float,
        follow_redirects: bool,
        trust_env: bool,
        cookie_file: str | None,
        max_response_bytes: int | None,
        cancel_event,
        cancel_source,
        ca_file: str | None,
        pinned_spki_sha256: bytes | None,
        output_file: Path | None,
    ) -> CurlResponse:
        raise_if_cancel_requested(cancel_event)
        raise_if_cancel_requested(cancel_source)
        request_id = uuid.uuid4().hex
        spec = {
            "request_id": request_id,
            "url": str(url),
            "method": str(method).upper(),
            "headers": {str(k): str(v) for k, v in (headers or {}).items()},
            "timeout_ms": max(1, int(float(timeout_sec) * 1000)),
            "connect_timeout_ms": max(1, int(float(connect_timeout) * 1000)),
            "follow_redirects": bool(follow_redirects),
            "trust_env": bool(trust_env),
            "cookie_file": str(cookie_file) if cookie_file is not None else "",
            "max_response_bytes": int(max_response_bytes) if max_response_bytes is not None else -1,
            "ca_file": str(Path(ca_file).resolve()) if ca_file is not None else "",
            "pinned_spki_sha256": (
                base64.b64encode(pinned_spki_sha256).decode("ascii")
                if pinned_spki_sha256 is not None
                else ""
            ),
            "output_file": str(output_file) if output_file is not None else "",
        }
        done = _watch_cancellation(
            (cancel_event, cancel_source),
            lambda: self._bridge.cancelRequest(request_id),
        )
        try:
            result = self._bridge.executeRequest(json.dumps(spec, ensure_ascii=False), body)
        finally:
            done.set()

        raise_if_cancel_requested(cancel_event)
        raise_if_cancel_requested(cancel_source)

        error_kind = str(_field(result, "errorKind", "") or "")
        error_message = str(_field(result, "errorMessage", "") or "")
        if error_kind == "cancelled":
            raise CancellationRequested(error_message or "request cancelled")
        if error_kind == "timeout":
            raise CurlTransportTimeout(error_message or "android HTTP request timed out", phase="request")
        if error_kind:
            raise CurlTransportError(error_message or f"android HTTP error ({error_kind})")

        status_code = int(_field(result, "statusCode", 0))
        headers_raw = str(_field(result, "headersJson", "{}") or "{}")
        parsed_headers = json.loads(headers_raw)
        if not isinstance(parsed_headers, dict):
            parsed_headers = {}
        resp_headers = {str(k).lower(): str(v) for k, v in parsed_headers.items()}

        if output_file is not None and status_code == 200 and bool(_field(result, "outputFileWritten", False)):
            return CurlResponse("", status_code, resp_headers)

        content = _coerce_bytes(_field(result, "bodyBytes", b""))
        return CurlResponse(content.decode("utf-8", errors="replace"), status_code, resp_headers, content)

    def stream_post_lines(
        self,
        *,
        url: str,
        headers: dict,
        payload_json: str,
        timeout_sec: float,
        first_byte_timeout_sec: float | None,
        yield_all_lines: bool,
        cancel_source,
    ) -> Iterable[CurlResponse | str]:
        raise_if_cancel_requested(cancel_source)
        idle_timeout = max(1.0, float(timeout_sec))
        first_timeout = idle_timeout if first_byte_timeout_sec is None else max(0.001, float(first_byte_timeout_sec))
        connect_timeout = max(0.001, min(15.0, first_timeout))
        request_id = uuid.uuid4().hex
        spec = {
            "request_id": request_id,
            "url": str(url),
            "method": "POST",
            "headers": {str(k): str(v) for k, v in (headers or {}).items()},
            "connect_timeout_ms": max(1, int(connect_timeout * 1000)),
            "read_timeout_ms": max(100, int(max(first_timeout, idle_timeout) * 1000)),
            "follow_redirects": True,
        }
        handle = self._bridge.openPostStream(json.dumps(spec, ensure_ascii=False), payload_json.encode("utf-8"))
        done = _watch_cancellation((cancel_source,), lambda: handle.close())
        response_lines: list[str] = []
        first_byte_seen = False
        try:
            open_error_kind = str(handle.errorKind() or "")
            open_error_msg = str(handle.errorMessage() or "")
            if open_error_kind == "timeout":
                raise CurlTransportTimeout(open_error_msg or "android stream connect timeout", phase="first_byte")
            if open_error_kind == "cancelled":
                raise CancellationRequested(open_error_msg or "stream cancelled")
            if open_error_kind:
                raise CurlTransportError(open_error_msg or f"android stream failed ({open_error_kind})")

            status_code = int(handle.statusCode())
            last_activity = time.monotonic()
            while True:
                raise_if_cancel_requested(cancel_source)
                active_timeout = first_timeout if not first_byte_seen else idle_timeout
                elapsed = time.monotonic() - last_activity
                if elapsed >= active_timeout:
                    phase = "first_byte" if not first_byte_seen else "stream_idle"
                    raise CurlTransportTimeout(
                        f"android HTTP stream timeout after {active_timeout:g}s",
                        phase=phase,
                    )
                wait_ms = max(50, min(250, int((active_timeout - elapsed) * 1000)))
                line = handle.readLine(wait_ms)
                err_kind = str(handle.errorKind() or "")
                err_msg = str(handle.errorMessage() or "")
                if err_kind == "read_timeout":
                    continue
                if err_kind == "cancelled":
                    raise CancellationRequested(err_msg or "stream cancelled")
                if err_kind == "timeout":
                    phase = "first_byte" if not first_byte_seen else "stream_idle"
                    raise CurlTransportTimeout(err_msg or "android stream timed out", phase=phase)
                if err_kind:
                    raise CurlTransportError(err_msg or f"android stream error ({err_kind})")
                if line is None:
                    break
                first_byte_seen = True
                last_activity = time.monotonic()
                text_line = str(line)
                response_lines.append(text_line)
                if 200 <= status_code < 300:
                    if text_line.startswith("data:"):
                        yield text_line[5:].strip()
                    elif yield_all_lines and text_line.strip():
                        yield text_line.strip()

            yield CurlResponse(body="\n".join(response_lines), status_code=status_code)
        finally:
            done.set()
            try:
                handle.close()
            except Exception:
                pass
