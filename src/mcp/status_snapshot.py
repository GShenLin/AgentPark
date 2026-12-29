"""Read-only MCP server lifecycle health snapshot and WebBackend API facade."""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from src.mcp.lifecycle import get_all_mcp_lifecycle_snapshots
from src.mcp.stdio_session_pool import StdioMcpSessionPool, get_stdio_mcp_session_pool
from src.workspace_settings import load_workspace_settings

REDACTED_VALUE = "[REDACTED]"

_SENSITIVE_KEY_TOKENS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "api-key",
    "access_key",
    "private_key",
    "credential",
    "bearer",
    "x-api-key",
    "x-auth",
)
_OPAQUE_SECRET_CONTAINER_KEYS = frozenset({"env", "headers", "extra_headers", "auth"})

_AUTH_HEADER_RE = re.compile(
    r"(?i)(?:(?<=^)|(?<=[\s,;{\"'\[\(]))(?P<q>[\"']?)((?:proxy-)?authorization)(?P=q)\s*[:=]\s*"
    r"(?:[\"']?(?:bearer|basic|token)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;\"'\}]+)",
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}")
_KV_SECRET_RE = re.compile(
    r"(?i)(?:(?<=^)|(?<=[\s,;{\"'\[\(&]))(?P<q>[\"']?)"
    r"([A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|private[_-]?key|secret|password|passwd|token|cookie))(?P=q)"
    r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;\"'&\}]+)"
)
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^@/\s]+)@")
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|xox[baprs]-[A-Za-z0-9-]+)\b"
)


def _is_sensitive_key(key: str) -> bool:
    normalized = str(key or "").strip().lower()
    if not normalized:
        return False
    if normalized in _OPAQUE_SECRET_CONTAINER_KEYS:
        return True
    return any(token in normalized for token in _SENSITIVE_KEY_TOKENS)


def redact_sensitive_text(text: object) -> str:
    """Scrub auth headers, bearer tokens, URL credentials, and secret key-value pairs."""
    value = str(text or "")
    if not value:
        return ""
    value = _URL_USERINFO_RE.sub(rf"\1{REDACTED_VALUE}@", value)
    value = _AUTH_HEADER_RE.sub(lambda m: f"{m.group('q')}{m.group(2)}{m.group('q')}: {REDACTED_VALUE}", value)
    value = _BEARER_RE.sub(rf"\1 {REDACTED_VALUE}", value)
    value = _KV_SECRET_RE.sub(lambda m: f"{m.group('q')}{m.group(2)}{m.group('q')}{m.group(3)}{REDACTED_VALUE}", value)
    value = _KNOWN_TOKEN_RE.sub(REDACTED_VALUE, value)
    return value


def redact_sensitive_value(value: Any, *, key_name: str = "") -> Any:
    """Recursively redact sensitive fields and strings in arbitrary JSON-like structures."""
    if key_name and _is_sensitive_key(key_name):
        return REDACTED_VALUE
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if _is_sensitive_key(key_str):
                result[key_str] = REDACTED_VALUE
            else:
                result[key_str] = redact_sensitive_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_sensitive_value(item) for item in value]
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value


def sanitize_endpoint_url(url: object) -> str:
    """Return scheme://host[:port]/path with credentials and query parameters stripped."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return REDACTED_VALUE
    if not parts.scheme or not parts.hostname:
        return redact_sensitive_text(raw)
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _load_configured_mcp_servers() -> dict[str, dict[str, Any]]:
    settings = load_workspace_settings()
    raw = settings.get("mcpServers") if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {
        str(name).strip(): dict(cfg)
        for name, cfg in raw.items()
        if str(name).strip() and isinstance(cfg, dict)
    }


def collect_stdio_pool_snapshot(
    pool: StdioMcpSessionPool | None = None,
) -> dict[str, Any]:
    """Collect safe, secret-free metrics for active and tracked stdio MCP sessions."""
    target = pool if pool is not None else get_stdio_mcp_session_pool()
    lock = getattr(target, "_lock", None)
    sessions_map = getattr(target, "_sessions", None)
    entries: list[tuple[Any, Any]] = []
    if lock is not None and isinstance(sessions_map, dict):
        with lock:
            entries = list(sessions_map.items())
    elif isinstance(sessions_map, dict):
        entries = list(sessions_map.items())

    session_rows: list[dict[str, Any]] = []
    for key, session in entries:
        alive = bool(getattr(session, "is_alive", False))
        ready_event = getattr(session, "_ready", None)
        ready = bool(ready_event.is_set()) if ready_event is not None else False
        startup_error = getattr(session, "_startup_error", None)
        healthy = alive and ready and startup_error is None
        idle_timeout = float(getattr(session, "_idle_timeout", 0.0) or 0.0)
        session_rows.append(
            {
                "server_name": str(getattr(key, "server_name", "") or ""),
                "alive": alive,
                "ready": ready,
                "healthy": healthy,
                "elicitation_enabled": bool(getattr(key, "elicitation_enabled", False)),
                "idle_timeout_seconds": idle_timeout,
            }
        )

    session_rows.sort(key=lambda item: (item["server_name"].casefold(), not item["alive"]))
    active_sessions = sum(1 for item in session_rows if item["alive"])
    healthy_sessions = sum(1 for item in session_rows if item["healthy"])
    starting_sessions = sum(1 for item in session_rows if item["alive"] and not item["ready"])
    return {
        "active_sessions": active_sessions,
        "healthy_sessions": healthy_sessions,
        "starting_sessions": starting_sessions,
        "total_tracked_sessions": len(session_rows),
        "sessions": session_rows,
    }


def build_mcp_status_snapshot(
    *,
    configured_servers: dict[str, Any] | None = None,
    pool: StdioMcpSessionPool | None = None,
    server_name: str | None = None,
) -> dict[str, Any]:
    """Build a read-only, secret-redacted health snapshot of MCP servers and stdio pool."""
    if configured_servers is None:
        config_map = _load_configured_mcp_servers()
    else:
        config_map = {
            str(name).strip(): dict(cfg)
            for name, cfg in configured_servers.items()
            if str(name).strip() and isinstance(cfg, dict)
        }

    lifecycle_map = get_all_mcp_lifecycle_snapshots()
    pool_snapshot = collect_stdio_pool_snapshot(pool)

    active_by_server: dict[str, int] = {}
    healthy_by_server: dict[str, int] = {}
    for row in pool_snapshot["sessions"]:
        sname = row["server_name"]
        if row["alive"]:
            active_by_server[sname] = active_by_server.get(sname, 0) + 1
        if row["healthy"]:
            healthy_by_server[sname] = healthy_by_server.get(sname, 0) + 1

    all_names = sorted(
        set(config_map.keys()) | set(lifecycle_map.keys()) | set(active_by_server.keys()),
        key=str.casefold,
    )
    filter_name = str(server_name or "").strip()
    if filter_name:
        all_names = [name for name in all_names if name == filter_name]

    servers: list[dict[str, Any]] = []
    for name in all_names:
        cfg = config_map.get(name) or {}
        life = lifecycle_map.get(name)
        transport = str(
            (life.get("transport") if life else "")
            or cfg.get("transport")
            or ("stdio" if cfg else "")
        ).strip()
        state = str(life.get("state") or "").strip() if life else (
            "ready" if healthy_by_server.get(name, 0) > 0 else "configured"
        )
        diagnostics = [
            redact_sensitive_text(item)
            for item in (life.get("diagnostics") or [] if life else [])
            if str(item or "").strip()
        ]
        metadata = redact_sensitive_value(life.get("metadata") or {}) if life else {}
        active_sessions = active_by_server.get(name, 0)
        healthy_sessions = healthy_by_server.get(name, 0)
        entry: dict[str, Any] = {
            "name": name,
            "label": str(cfg.get("label") or cfg.get("name") or name).strip() or name,
            "transport": transport,
            "configured": name in config_map,
            "state": state,
            "healthy": state == "ready" or (healthy_sessions > 0 and state != "failed"),
            "tool_count": int(life.get("tool_count") or 0) if life else 0,
            "active_sessions": active_sessions,
            "healthy_sessions": healthy_sessions,
            "updated_at": str(life.get("updated_at") or "") if life else "",
            "diagnostics": diagnostics,
            "metadata": metadata if isinstance(metadata, dict) else {},
        }
        raw_url = cfg.get("url") or cfg.get("serverUrl")
        if raw_url:
            entry["endpoint"] = sanitize_endpoint_url(raw_url)
        servers.append(entry)

    return {
        "servers": servers,
        "pool": pool_snapshot,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


class McpStatusApi:
    """Read-only WebBackend API ready to mount at GET /api/mcp/status."""

    def __init__(
        self,
        core: Any = None,
        *,
        configured_servers_provider: Callable[[], dict[str, Any] | None] | None = None,
        pool_provider: Callable[[], StdioMcpSessionPool] | None = None,
    ) -> None:
        self.core = core
        self._configured_servers_provider = configured_servers_provider
        self._pool_provider = pool_provider

    def get_status(self, server_name: str | None = None) -> dict[str, Any]:
        """Return read-only MCP lifecycle and stdio pool health snapshot."""
        configured = (
            self._configured_servers_provider()
            if self._configured_servers_provider is not None
            else None
        )
        pool = self._pool_provider() if self._pool_provider is not None else None
        return build_mcp_status_snapshot(
            configured_servers=configured,
            pool=pool,
            server_name=server_name,
        )


__all__ = [
    "McpStatusApi",
    "REDACTED_VALUE",
    "build_mcp_status_snapshot",
    "collect_stdio_pool_snapshot",
    "redact_sensitive_text",
    "redact_sensitive_value",
    "sanitize_endpoint_url",
]
