from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import Any
from fastapi import Request

from src.cli_provider_runtime.http_transport import UpstreamHttpError, UpstreamTransportError

from .store import GatewayRouteError


_WRITE_LOCK = threading.Lock()


class PublicGatewayAccessLog:
    """Append-only, redacted request diagnostics for the public model gateway."""

    def __init__(self, workspace_root: str) -> None:
        self.path = os.path.join(workspace_root, ".runtime", "public-gateway-access.log")

    def record(self, event: str, **fields: Any) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": str(event),
            **fields,
        }
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with _WRITE_LOCK:
            with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
                handle.flush()


    def recent_requests(self, limit: int = 50) -> list[dict[str, Any]]:
        # Bound management reads independently of the on-disk log size.
        try:
            with open(self.path, "rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                start = max(0, size - 1024 * 1024)
                handle.seek(start)
                if start:
                    handle.readline()
                lines = handle.read(max(0, size - handle.tell())).splitlines()
        except FileNotFoundError:
            return []

        rows = []
        seen = set()
        fields = (
            "timestamp", "event", "requestId", "clientIp", "method", "path",
            "keyId", "keyName", "assignedProviderId", "providerId", "publicModel",
            "status", "reason", "errorType", "durationMs", "requestParameters", "upstreamStreamError",
        )
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(entry, dict) or entry.get("event") == "usage_record_failed":
                continue
            request_id = entry.get("requestId")
            if not isinstance(request_id, str) or request_id in seen:
                continue
            seen.add(request_id)
            rows.append({field: entry.get(field) for field in fields})
            if len(rows) >= limit:
                break
        return rows


def failure_reason(exc: Exception, stage: str) -> str:
    if isinstance(exc, GatewayRouteError):
        return exc.reason
    if isinstance(exc, UpstreamHttpError):
        return "upstream_http_error"
    if isinstance(exc, UpstreamTransportError):
        message = str(exc).lower()
        for reason, hints in (
            ("upstream_timeout", ("timed out", "timeout")),
            ("upstream_dns_error", ("resolve host", "resolve proxy")),
            ("upstream_tls_error", ("ssl", "tls", "certificate")),
            ("upstream_connect_error", ("failed to connect", "could not connect", "connection refused")),
            ("upstream_connection_lost", ("connection reset", "recv failure", "transfer closed")),
        ):
            if any(hint in message for hint in hints):
                return reason
        return "upstream_network_error"
    if stage == "stream":
        return "stream_exception"
    if stage == "upstream":
        return "upstream_dispatch_error"
    return "routing_error"


def request_fields(request: Request, request_id: str) -> dict[str, Any]:
    return {
        "requestId": request_id,
        "clientIp": request.client.host if request.client else "",
        "method": request.method,
        "path": request.url.path,
        "userAgent": request.headers.get("user-agent", "")[:200],
        "authorizationPresent": bool(request.headers.get("authorization") or request.headers.get("x-api-key")),
    }


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex}"


__all__ = ["PublicGatewayAccessLog", "failure_reason", "request_fields", "new_request_id"]
