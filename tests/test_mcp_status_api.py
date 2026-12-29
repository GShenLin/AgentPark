"""Tests for MCP server lifecycle health snapshot, secret redaction, and read-only status API."""
from __future__ import annotations

from datetime import datetime
import json
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.mcp.lifecycle import (
    get_all_mcp_lifecycle_snapshots,
    list_mcp_lifecycle_snapshots,
    mark_mcp_configured,
    mark_mcp_failed,
    mark_mcp_ready,
    mark_mcp_starting,
    mark_mcp_stopped,
    reset_mcp_lifecycle,
)
from src.mcp.status_snapshot import (
    McpStatusApi,
    REDACTED_VALUE,
    build_mcp_status_snapshot,
    redact_sensitive_text,
    sanitize_endpoint_url,
)
from src.mcp.stdio_session_pool import StdioMcpSessionPool
from src.mcp.stdio_session_worker import StdioSessionKey


def _make_fake_session(*, alive: bool, ready: bool, startup_error=None, idle_timeout: float = 300.0):
    ev = threading.Event()
    if ready:
        ev.set()
    return SimpleNamespace(
        is_alive=alive,
        _ready=ev,
        _startup_error=startup_error,
        _idle_timeout=idle_timeout,
    )


def test_lifecycle_list_and_all_snapshots():
    reset_mcp_lifecycle()
    try:
        mark_mcp_configured("z-server", transport="stdio")
        mark_mcp_starting("a-server", transport="streamable_http")
        mark_mcp_ready("a-server", transport="streamable_http", tool_count=5)
        mark_mcp_failed("b-server", "connection refused", transport="stdio")
        mark_mcp_stopped("c-server", transport="stdio")

        all_map = get_all_mcp_lifecycle_snapshots()
        listed = list_mcp_lifecycle_snapshots()
        assert list(all_map.keys()) == ["a-server", "b-server", "c-server", "z-server"]
        assert [item["name"] for item in listed] == ["a-server", "b-server", "c-server", "z-server"]
        assert all_map["a-server"]["state"] == "ready"
        assert all_map["a-server"]["tool_count"] == 5
        assert all_map["b-server"]["state"] == "failed"
    finally:
        reset_mcp_lifecycle()


def test_build_mcp_status_snapshot_combines_lifecycle_pool_and_redacts_secrets():
    reset_mcp_lifecycle()
    pool = StdioMcpSessionPool()
    try:
        configured = {
            "alpha": {
                "transport": "stdio",
                "label": "Alpha Tools",
                "command": "python",
                "args": ["-m", "alpha_mcp"],
                "env": {
                    "OPENAI_API_KEY": "sk-secret-alpha-99999999",
                    "DB_PASSWORD": "ultra-secret-db-password",
                },
            },
            "beta-http": {
                "transport": "streamable_http",
                "url": "https://alice:hunter2secret@mcp.example.com:8443/v1/mcp?token=querytok999&api_key=qkey888",
                "headers": {
                    "Authorization": "Bearer super-secret-jwt-value",
                    "X-Api-Key": "header-secret-777",
                },
            },
            "gamma-idle": {
                "transport": "stdio",
            },
        }
        mark_mcp_ready(
            "alpha",
            transport="stdio",
            tool_count=4,
            metadata={
                "version": "1.2.0",
                "env": {"LEAK_ENV": "env-meta-secret"},
                "authorization": "Bearer meta-bearer-secret",
            },
        )
        mark_mcp_failed(
            "beta-http",
            "HTTP 401 failed with Authorization: Bearer diag-bearer-secret token=diag-tok-123 "
            "url=https://bob:bobpass@internal.host/mcp sk-diagkey12345678",
            transport="streamable_http",
            metadata={"headers": {"Authorization": "Basic dXNlcjpwYXNz"}},
        )

        # Seed fake active/starting sessions into pool with sensitive env in StdioSessionKey.
        key_alive = StdioSessionKey(
            server_name="alpha",
            command="python",
            args=("-m", "alpha_mcp", "--token", "cli-secret"),
            cwd="/work",
            env=(("SECRET_TOKEN", "pool-env-secret-42"),),
            elicitation_enabled=True,
        )
        key_starting = StdioSessionKey(
            server_name="alpha",
            command="python",
            args=("-m", "alpha_mcp"),
            cwd="/work",
            env=(("API_KEY", "pool-env-secret-99"),),
            elicitation_enabled=False,
        )
        with pool._lock:
            pool._sessions[key_alive] = _make_fake_session(alive=True, ready=True, idle_timeout=120.0)
            pool._sessions[key_starting] = _make_fake_session(alive=True, ready=False, idle_timeout=60.0)

        snapshot = build_mcp_status_snapshot(configured_servers=configured, pool=pool)
        # Validate top-level schema & ISO timestamp.
        assert set(snapshot.keys()) == {"servers", "pool", "generated_at"}
        datetime.fromisoformat(snapshot["generated_at"])

        assert snapshot["pool"]["active_sessions"] == 2
        assert snapshot["pool"]["healthy_sessions"] == 1
        assert snapshot["pool"]["starting_sessions"] == 1
        assert snapshot["pool"]["total_tracked_sessions"] == 2

        by_name = {item["name"]: item for item in snapshot["servers"]}
        assert list(by_name.keys()) == ["alpha", "beta-http", "gamma-idle"]

        assert by_name["alpha"]["state"] == "ready"
        assert by_name["alpha"]["healthy"] is True
        assert by_name["alpha"]["tool_count"] == 4
        assert by_name["alpha"]["active_sessions"] == 2
        assert by_name["alpha"]["healthy_sessions"] == 1
        assert by_name["alpha"]["metadata"]["version"] == "1.2.0"
        assert by_name["alpha"]["metadata"]["env"] == REDACTED_VALUE
        assert by_name["alpha"]["metadata"]["authorization"] == REDACTED_VALUE

        assert by_name["beta-http"]["state"] == "failed"
        assert by_name["beta-http"]["healthy"] is False
        assert by_name["beta-http"]["endpoint"] == "https://mcp.example.com:8443/v1/mcp"
        assert by_name["beta-http"]["metadata"]["headers"] == REDACTED_VALUE
        assert REDACTED_VALUE in by_name["beta-http"]["diagnostics"][0]

        assert by_name["gamma-idle"]["state"] == "configured"
        assert by_name["gamma-idle"]["healthy"] is False

        # Strict secret redaction assertion over the entire serialized JSON payload!
        serialized = json.dumps(snapshot, ensure_ascii=False)
        for forbidden in [
            "sk-secret-alpha-99999999",
            "ultra-secret-db-password",
            "hunter2secret",
            "querytok999",
            "qkey888",
            "super-secret-jwt-value",
            "header-secret-777",
            "env-meta-secret",
            "meta-bearer-secret",
            "diag-bearer-secret",
            "diag-tok-123",
            "bobpass",
            "sk-diagkey12345678",
            "dXNlcjpwYXNz",
            "pool-env-secret-42",
            "pool-env-secret-99",
            "cli-secret",
            "SECRET_TOKEN",
        ]:
            assert forbidden not in serialized, f"Leaked secret in MCP status snapshot: {forbidden}"
    finally:
        reset_mcp_lifecycle()


def test_redact_helpers_preserve_normal_diagnostics():
    msg = "MCP reply exceeded 8 MiB and was discarded. Connection closed."
    assert redact_sensitive_text(msg) == msg
    assert sanitize_endpoint_url("http://127.0.0.1:8766/mcp/?secret=123") == "http://127.0.0.1:8766/mcp/"


def test_mcp_status_api_fastapi_route_get_and_filter():
    reset_mcp_lifecycle()
    pool = StdioMcpSessionPool()
    try:
        mark_mcp_ready("docs-mcp", transport="streamable_http", tool_count=3)
        mark_mcp_failed("broken-mcp", "Bearer top-secret-token failed", transport="stdio")

        api = McpStatusApi(
            configured_servers_provider=lambda: {
                "docs-mcp": {"transport": "streamable_http", "headers": {"Authorization": "Bearer hidden-1"}},
                "broken-mcp": {"transport": "stdio", "env": {"API_KEY": "hidden-2"}},
            },
            pool_provider=lambda: pool,
        )
        app = FastAPI()
        app.get("/api/mcp/status")(api.get_status)
        client = TestClient(app)

        resp = client.get("/api/mcp/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["pool"]["active_sessions"] == 0
        assert [item["name"] for item in body["servers"]] == ["broken-mcp", "docs-mcp"]
        assert "hidden-1" not in resp.text
        assert "hidden-2" not in resp.text
        assert "top-secret-token" not in resp.text

        # Query parameter filtering.
        filtered = client.get("/api/mcp/status", params={"server_name": "docs-mcp"})
        assert filtered.status_code == 200
        fbody = filtered.json()
        assert len(fbody["servers"]) == 1
        assert fbody["servers"][0]["name"] == "docs-mcp"
        assert fbody["servers"][0]["healthy"] is True
    finally:
        reset_mcp_lifecycle()
