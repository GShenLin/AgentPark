"""Tests for Codex capability probing, fail-closed approvals, non-blocking dispatch, and A0 isolation."""
from __future__ import annotations

import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from nodes.codex_node.runtime.app_server_client import CodexAppServerClient, CodexAppServerError
from nodes.codex_node.runtime.capabilities import (
    CodexCapabilityCache,
    probe_codex_capabilities,
    probe_experimental_features,
)
from nodes.codex_node.runtime.server_requests import (
    CodexServerRequestHandlers,
    ServerRequestRouter,
    build_interactive_approval_handler,
)


def test_capability_probe_handles_compact_states_pagination_thread_id_fallback_and_cache():
    def request_compact(method, params, **_kwargs):
        if method == "model/list":
            return {"data": [{"id": "gpt-6.3-astra", "model": "gpt-6.3-astra", "isDefault": True}], "nextCursor": None}
        if method == "experimentalFeature/list":
            assert params.get("compact") is True and params.get("threadId") == "thr-9"
            if not params.get("cursor"):
                return {
                    "data": [],
                    "states": [["additional_context_getter", "underDevelopment", True, False]],
                    "nextCursor": "p2",
                }
            return {
                "data": [],
                "states": [{"name": "other_flag", "stage": "beta", "enabled": False, "defaultEnabled": False}],
                "nextCursor": None,
            }
        raise AssertionError(method)

    caps = probe_codex_capabilities(
        request_compact,
        executable_path="codex",
        cli_version="0.180.0",
        provider_id="openai",
        account_id="acct-1",
        workspace_key="ws-a",
        thread_id="thr-9",
        feature_names=["additional_context_getter"],
    )
    assert len(caps.models) == 1 and len(caps.experimental_features) == 1
    assert caps.experimental_features[0]["name"] == "additional_context_getter"

    cache = CodexCapabilityCache()
    cache.put(executable_path="codex", capabilities=caps)
    assert cache.get(executable_path="codex", cli_version="0.180.0", provider_id="openai", account_id="acct-1", workspace_key="ws-a") is caps
    assert cache.get(executable_path="codex", cli_version="0.181.0", provider_id="openai", account_id="acct-1", workspace_key="ws-a") is None
    assert cache.get(executable_path="codex", cli_version="0.180.0", provider_id="openai", account_id="acct-1", workspace_key="ws-b") is None
    assert cache.invalidate(account_id="acct-1") == 1

    # On -32602 for compact/names, threadId MUST be preserved in the first fallback retry.
    fallback_params: list[dict] = []

    def request_preserves_thread(method, params, **_kwargs):
        fallback_params.append(dict(params))
        if "compact" in params or "names" in params:
            raise CodexAppServerError("invalid params", rpc_error={"code": -32602})
        return {"data": [{"name": "flag_a", "stage": "beta", "enabled": True}], "nextCursor": None}

    feats, _warns = probe_experimental_features(request_preserves_thread, names=["flag_a"], thread_id="thr-5")
    assert len(feats) == 1
    assert fallback_params[1] == {"threadId": "thr-5"}

    features, warnings = probe_experimental_features(
        lambda *_a, **_k: (_ for _ in ()).throw(CodexAppServerError("missing", rpc_error={"code": -32601}))
    )
    assert features == [] and any("not supported" in w for w in warnings)


def test_server_request_router_enforces_fresh_approvals_empty_available_decisions_and_barrier():
    seen_approvals = []
    router = ServerRequestRouter(
        CodexServerRequestHandlers(
            on_approval=lambda _m, params: (seen_approvals.append(params.get("approvalId")), {"decision": "accept"})[1],
            on_dynamic_tool_call=lambda params: {"output": f"ran:{params.get('name')}"},
        )
    )

    assert router.route("item/commandExecution/requestApproval", {"approvalId": "apr-1"}) == ({"decision": "accept"}, None, False)
    assert router.route("item/commandExecution/requestApproval", {"approvalId": "apr-1"}) == ({"decision": "decline"}, None, True)
    assert router.route("item/commandExecution/requestApproval", {"approvalId": "apr-2"}) == ({"decision": "accept"}, None, False)
    assert seen_approvals == ["apr-1", "apr-2"]

    # Explicit empty availableDecisions=[] MUST fail closed to decline even if handler returns accept.
    assert router.route("item/commandExecution/requestApproval", {"approvalId": "apr-empty", "availableDecisions": []}) == (
        {"decision": "decline"}, None, True
    )
    assert router.route("item/tool/call", {"name": "inspect"}) == ({"output": "ran:inspect"}, None, False)

    # Barrier race with same approvalId: at most one thread invokes handler.
    barrier = threading.Barrier(2)
    handler_calls = []
    race_router = ServerRequestRouter(
        CodexServerRequestHandlers(
            on_approval=lambda _m, p: (handler_calls.append(p["approvalId"]), {"decision": "accept"})[1]
        )
    )
    results = []

    def worker():
        barrier.wait(5)
        results.append(race_router.route("item/commandExecution/requestApproval", {"approvalId": "same-id"}))

    t1, t2 = threading.Thread(target=worker), threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(5); t2.join(5)
    assert len(handler_calls) == 1
    assert sorted(r[0]["decision"] for r in results) == ["accept", "decline"]


def test_approval_bridge_fails_closed_on_empty_or_disallowed_decisions(monkeypatch):
    created_schemas = []
    monkeypatch.setattr(
        "nodes.codex_node.runtime.server_requests.create_node_interaction",
        lambda **kwargs: (created_schemas.append(kwargs["schema"]), {"id": "req-1", "status": "pending"})[1],
    )
    monkeypatch.setattr(
        "nodes.codex_node.runtime.server_requests.read_interaction_request",
        lambda _id: {"id": "req-1", "status": "submitted", "response": {"values": {}}},
    )
    handler = build_interactive_approval_handler(graph_id="g1", node_id="n1", cwd=".")
    assert handler("item/commandExecution/requestApproval", {"availableDecisions": ["decline"]}) == {"decision": "decline"}
    assert created_schemas[0]["fields"][0]["required"] is True
    assert created_schemas[0]["fields"][0]["default"] == "decline"
    assert [o["value"] for o in created_schemas[0]["fields"][0]["options"]] == ["decline"]


def test_app_server_client_nonblocking_dispatch_and_broken_stdout_detection():
    approval_entered = threading.Event()
    release_approval = threading.Event()
    sent_payloads: list[dict] = []

    client = object.__new__(CodexAppServerClient)
    client._write_lock = threading.Lock()
    client._request_lock = threading.Lock()
    client._close_lock = threading.Lock()
    client._closed = False
    client._stdout_closed = False
    client._stdout_error = ""
    client._generation = 1
    client._replied_requests = set()
    client._notifications = queue.Queue()
    client._pending = {}
    client._stderr_lines = []
    client._proc = SimpleNamespace(poll=lambda: None)
    client._request_router = ServerRequestRouter(
        CodexServerRequestHandlers(
            on_approval=lambda _m, _p: (approval_entered.set(), release_approval.wait(5), {"decision": "accept"})[2]
        )
    )
    client._send = lambda payload: sent_payloads.append(payload)

    client._handle_server_request(
        {"id": 99, "method": "item/commandExecution/requestApproval", "params": {"approvalId": "apr-nb"}}
    )
    assert approval_entered.wait(2)
    assert sent_payloads == []
    release_approval.set()
    deadline = time.monotonic() + 2.0
    while not sent_payloads and time.monotonic() < deadline:
        time.sleep(0.02)
    assert sent_payloads == [{"id": 99, "result": {"decision": "accept"}}]

    client._stdout_closed = True
    client._stdout_error = "bad UTF-8"
    assert client.is_alive() is False
    with pytest.raises(CodexAppServerError, match="protocol stream failed"):
        client._raise_if_exited()


def test_cli_session_runtime_skips_codex_command_resolution_for_non_codex_nodes(monkeypatch, tmp_path):
    from src.web_backend.cli_session_runtime import CliSessionRuntime

    called = []
    monkeypatch.setattr(
        "src.web_backend.cli_session_runtime.resolve_command",
        lambda hid, cmd="": (called.append((hid, cmd)), cmd)[1],
    )
    node_dir = tmp_path / "Agent"
    node_dir.mkdir()
    (node_dir / "config.json").write_text(json.dumps({"node_id": "Agent", "type_id": "agent_node"}), encoding="utf-8")

    class _Graph:
        @staticmethod
        def _sanitize_graph_id(_g): return "default"
        @staticmethod
        def _resolve_existing_node_id(_g, n): return n
        @staticmethod
        def _node_config_path(_n, _g): return str(node_dir / "config.json")
        @staticmethod
        def _node_memory_path(_n, _g): return str(node_dir / "memory.md")
        @staticmethod
        def _node_messages_path(_n, _g): return str(node_dir / "messages.jsonl")

    runtime = CliSessionRuntime(SimpleNamespace(graph_runtime=_Graph(), core=SimpleNamespace()))
    assert runtime.list_cli_sessions("Agent", "default")["supported"] is False
    assert called == []
