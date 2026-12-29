"""Tests for Codex isolatedDynamicTools mode and turn-boundary steer handle expiry."""
from __future__ import annotations

from contextlib import nullcontext
import json
import os
import queue
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from nodes.codex_node.config import load_codex_node_run_request
from nodes.codex_node.runtime.active_turn import run_active_turn
from nodes.codex_node.runtime.app_server_client import CodexAppServerClient, CodexAppServerError
from nodes.codex_node.runtime.server_requests import CodexServerRequestHandlers, ServerRequestRouter
from nodes.codex_node.runtime.session_manager import CodexSessionManager, CodexSessionSpec
from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME, read_selected_thread_id
from nodes.codex_node.runtime.turn_controls import ActiveTurnHandle, TurnHandleExpiredError
from src.harness.acp_client import AcpClient
from src.harness.acp_turn import run_acp_turn
from src.harness.adapters.codex import Adapter
from src.harness.contracts import HarnessContext
from src.harness.events import HarnessEvents
from src.runtime_cancellation import CancellationRequested, CancellationSignal


def test_isolated_dynamic_tools_config_and_adapter_enforce_ephemeral_and_empty_mcp(tmp_path, monkeypatch):
    node_dir = tmp_path / "IsolatedNode"
    node_dir.mkdir()
    cfg_path = node_dir / "config.json"

    # Missing base_instructions fails fast.
    cfg_path.write_text(
        json.dumps({
            "provider_id": "openai",
            "model": "gpt-6.3-astra",
            "working_path": str(tmp_path),
            "instruction": "Only inspect JSON payloads.",
            "isolated_dynamic_tools": True,
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="requires explicit base_instructions"):
        load_codex_node_run_request({}, config_path=str(cfg_path))

    # Non-boolean flag fails fast.
    cfg_path.write_text(
        json.dumps({
            "provider_id": "openai",
            "working_path": str(tmp_path),
            "isolated_dynamic_tools": "yes",
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must be a boolean"):
        load_codex_node_run_request({}, config_path=str(cfg_path))

    # Valid isolated config skips group MCP attachment and forces ephemeral=True.
    cfg_path.write_text(
        json.dumps({
            "provider_id": "openai",
            "model": "gpt-6.3-astra",
            "working_path": str(tmp_path),
            "sandbox": "read-only",
            "base_instructions": "Strict isolated evaluator.",
            "instruction": "Return structured JSON only.",
            "isolated_dynamic_tools": True,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "src.harness.provider_binding.ConfigLoader",
        lambda: SimpleNamespace(get_provider_config=lambda _pid: {
            "model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"], "type": "openai", "supportmode": ["chat"],
        }),
    )
    monkeypatch.setattr(
        "src.harness.adapters.codex.resolve_member_group",
        lambda *_a, **_k: pytest.fail("isolated_dynamic_tools must not resolve group MCP context"),
    )
    req, spec = Adapter()._spec(HarnessContext(str(cfg_path), str(node_dir), {"graph_id": "g1", "node_instance_id": "n1"}))
    assert req.isolated_dynamic_tools is True
    assert spec.isolated_dynamic_tools is True
    assert spec.ephemeral is True
    assert spec.mcp_servers == ()
    assert spec.base_instructions == "Strict isolated evaluator."
    assert spec.developer_instructions == "Return structured JSON only."


def test_isolated_dynamic_tools_aborts_without_prompt_when_server_does_not_confirm(tmp_path):
    released: list[str] = []
    rpc_calls: list[tuple[str, dict]] = []

    class _FakeGateway:
        def register(self, _pid, *, model=""):
            return SimpleNamespace(base_url="http://127.0.0.1:9999", token="tok-iso")
        def release(self, tok):
            released.append(tok)
        def observe_requests(self, _tok, _cb):
            return nullcontext()

    def _make_client(*, confirm_isolated: bool):
        class _Client(CodexAppServerClient):
            def __init__(self, _cmd: str) -> None:
                self._closed = False
                self._stdout_closed = False
                self._request_router = ServerRequestRouter()
                self.last_thread_start = None
                self.closed_flag = False

            def is_alive(self) -> bool:
                return not self.closed_flag

            def close(self) -> None:
                self.closed_flag = True

            def request(self, method: str, params: dict, **_kw):
                rpc_calls.append((method, dict(params)))
                if method == "model/list":
                    return {"data": [{"id": "gpt-6.3-astra", "model": "gpt-6.3-astra", "isDefault": True}]}
                if method == "thread/start":
                    return {
                        "thread": {"id": "thr-iso-1", "turns": []},
                        "model": params["model"],
                        "modelProvider": params["modelProvider"],
                        "isolatedDynamicTools": confirm_isolated,
                    }
                raise AssertionError(f"Unexpected RPC method: {method}")

            def run_turn(self, _tid, _text, **_kw):
                rpc_calls.append(("turn/start", {"text": _text}))
                return "isolated-result"

        return _Client

    state_path = str(tmp_path / THREAD_STATE_FILENAME)
    spec = CodexSessionSpec(
        session_key="iso-1",
        provider_id="openai",
        model="gpt-6.3-astra",
        command="codex",
        cwd=str(tmp_path),
        sandbox="read-only",
        state_path=state_path,
        base_instructions="Isolated base",
        developer_instructions="Isolated dev",
        isolated_dynamic_tools=True,
        ephemeral=True,
    )

    # 1. Server does NOT confirm isolatedDynamicTools -> raises BEFORE turn/start and cleans up lease.
    mgr_fail = CodexSessionManager(gateway=_FakeGateway(), client_factory=_make_client(confirm_isolated=False))
    with pytest.raises(CodexAppServerError, match="did not confirm isolatedDynamicTools"):
        mgr_fail.run_turn(spec, "Should never be sent")
    assert not any(m == "turn/start" for m, _ in rpc_calls)
    assert released == ["tok-iso"]
    assert read_selected_thread_id(state_path) == ""

    # 2. Server DOES confirm -> sends ephemeral=True, environments=[], no thread history persisted on disk.
    rpc_calls.clear()
    mgr_ok = CodexSessionManager(gateway=_FakeGateway(), client_factory=_make_client(confirm_isolated=True))
    out = mgr_ok.run_turn(spec, "Run isolated job")
    assert out == "isolated-result"
    start_params = next(p for m, p in rpc_calls if m == "thread/start")
    assert start_params["isolatedDynamicTools"] is True
    assert start_params["ephemeral"] is True
    assert start_params["environments"] == []
    assert read_selected_thread_id(state_path) == ""
    assert not os.path.exists(state_path)
    mgr_ok.close_all()


def test_active_turn_handle_expires_on_goal_continuation_cancel_and_allows_steer_during_approval():
    # 1. Direct ActiveTurnHandle atomic expiry & turnId mismatch rejection.
    sent_steers: list[dict] = []

    class _DirectClient:
        def request(self, method, params, **_kw):
            assert method == "turn/steer"
            sent_steers.append(dict(params))
            return {"turnId": params["expectedTurnId"]}

    h = ActiveTurnHandle("thr-1", "turn-1")
    assert h.steer(_DirectClient(), "steer ok")["turnId"] == "turn-1"
    assert h.expire("goal_continuation") is True
    assert h.expire("duplicate") is False
    with pytest.raises(TurnHandleExpiredError, match="goal_continuation"):
        h.steer(_DirectClient(), "late steer")
    assert len(sent_steers) == 1

    # 2. Live turn loop: steer works while approval handler is blocked, AND old handle expires on Goal continuation.
    approval_entered = threading.Event()
    release_approval = threading.Event()
    handles_seen: list[ActiveTurnHandle | None] = []
    steer_calls: list[dict] = []
    pending_inputs: queue.Queue[str] = queue.Queue()

    class _LoopClient:
        def __init__(self) -> None:
            self._notifications: queue.Queue = queue.Queue()
            self.router = ServerRequestRouter(
                CodexServerRequestHandlers(
                    on_approval=lambda _m, _p: (approval_entered.set(), release_approval.wait(5), {"decision": "accept"})[2]
                )
            )

        def _raise_if_exited(self) -> None:
            pass

        def request(self, method, params, **_kw):
            if method == "turn/start":
                # Simulate an async approval request blocking in background worker while turn-1 is running.
                self.router.dispatch(
                    generation=1,
                    request_id=77,
                    method="item/commandExecution/requestApproval",
                    params={"approvalId": "apr-wait"},
                    on_declined=lambda *_: None,
                    on_reply=lambda _payload: None,
                )
                return {"turn": {"id": "turn-1"}}
            if method == "turn/steer":
                steer_calls.append(dict(params))
                return {"turnId": params["expectedTurnId"]}
            if method == "turn/interrupt":
                return {}
            raise AssertionError(method)

    client = _LoopClient()

    def driver():
        assert approval_entered.wait(2.0)
        # Send steer WHILE approval is still pending!
        pending_inputs.put("steer during approval wait")
        deadline = time.monotonic() + 2.0
        while not steer_calls and time.monotonic() < deadline:
            time.sleep(0.02)
        assert steer_calls and steer_calls[0]["expectedTurnId"] == "turn-1"
        release_approval.set()

        # Simulate Goal continuation switching to turn-2 under rootTurnId=turn-1.
        client._notifications.put({
            "method": "turn/started",
            "params": {"threadId": "thr-1", "turnId": "turn-2", "turn": {"id": "turn-2", "rootTurnId": "turn-1"}},
        })
        deadline = time.monotonic() + 2.0
        while not any(h is not None and h.turn_id == "turn-2" for h in handles_seen) and time.monotonic() < deadline:
            time.sleep(0.02)

        # Handle for turn-1 MUST already be expired and reject late steer!
        handle_1 = next(h for h in handles_seen if h is not None and h.turn_id == "turn-1")
        assert handle_1.is_expired is True
        with pytest.raises(TurnHandleExpiredError):
            handle_1.steer(client, "late steer targeting turn-1")

        # Handle for turn-2 accepts steer for turn-2.
        pending_inputs.put("steer turn-2")
        deadline = time.monotonic() + 2.0
        while len(steer_calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

        client._notifications.put({
            "method": "item/completed",
            "params": {"threadId": "thr-1", "turnId": "turn-2", "item": {"type": "agentMessage", "id": "m2", "text": "goal-done"}},
        })
        client._notifications.put({
            "method": "turn/completed",
            "params": {"threadId": "thr-1", "turnId": "turn-2", "turn": {"id": "turn-2", "status": "completed"}},
        })

    def consume_inputs():
        out = []
        while True:
            try:
                out.append(pending_inputs.get_nowait())
            except queue.Empty:
                return out

    t = threading.Thread(target=driver, daemon=True)
    t.start()
    result = run_active_turn(
        client,
        "thr-1",
        "start goal",
        error_type=CodexAppServerError,
        event_handler=None,
        cancel_source=None,
        consume_user_inputs=consume_inputs,
        on_handle_changed=handles_seen.append,
    )
    t.join(3)
    assert result == "goal-done"
    assert [c["expectedTurnId"] for c in steer_calls] == ["turn-1", "turn-2"]
    handle_2 = next(h for h in handles_seen if h is not None and h.turn_id == "turn-2")
    assert handle_2.is_expired is True

    # 3. Cancellation also atomically expires the active handle.
    cancel_sig = CancellationSignal()
    cancel_handles: list[ActiveTurnHandle | None] = []

    class _CancelClient:
        def __init__(self) -> None:
            self._notifications: queue.Queue = queue.Queue()

        def _raise_if_exited(self) -> None:
            pass

        def request(self, method, _params, **_kw):
            if method == "turn/start":
                cancel_sig.set()
                return {"turn": {"id": "turn-c1"}}
            if method == "turn/interrupt":
                self._notifications.put({
                    "method": "turn/completed",
                    "params": {"threadId": "thr-1", "turnId": "turn-c1", "turn": {"id": "turn-c1", "status": "interrupted"}},
                })
                return {}
            raise AssertionError(method)

    with pytest.raises(CancellationRequested):
        run_active_turn(
            _CancelClient(), "thr-1", "go", error_type=CodexAppServerError,
            event_handler=None, cancel_source=cancel_sig, consume_user_inputs=None,
            on_handle_changed=cancel_handles.append,
        )
    c_handle = next(h for h in cancel_handles if h is not None)
    assert c_handle.is_expired is True and c_handle.expired_reason == "cancelled"


def test_acp_turn_steer_works_during_permission_wait_and_isolates_turn_boundaries(tmp_path):
    source = """import sys, json
p1 = json.loads(input())
assert p1["method"] == "session/prompt"
print(json.dumps({"jsonrpc":"2.0","id":"perm-1","method":"session/request_permission","params":{
    "sessionId":"s1",
    "toolCall":{"toolCallId":"tc-1","title":"Run build"},
    "options":[{"optionId":"allow","kind":"allow_once","name":"Allow"},{"optionId":"reject","kind":"reject_once","name":"Reject"}]
}}), flush=True)
steer = None
perm_reply = None
while steer is None or perm_reply is None:
    msg = json.loads(input())
    if msg.get("method") == "_session/steering":
        steer = msg
        print(json.dumps({"jsonrpc":"2.0","id":steer["id"],"result":{"outcome":"injected"}}), flush=True)
    elif msg.get("id") == "perm-1":
        perm_reply = msg
    else:
        raise AssertionError(f"Unexpected message: {msg}")
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"perm+steered:" + steer["params"]["prompt"][0]["text"]}}}}), flush=True)
print(json.dumps({"jsonrpc":"2.0","id":p1["id"],"result":{"stopReason":"end_turn"}}), flush=True)
"""
    client = AcpClient(
        [sys.executable, "-u", "-c", source],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        on_update=lambda _: None,
    )
    sent = False
    ready = threading.Event()

    def consume():
        nonlocal sent
        if ready.is_set() and not sent:
            sent = True
            return ["adjust build flags"]
        return []

    def on_permission(_call, interrupted, _offered=None):
        ready.set()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            interrupted()
            if sent:
                time.sleep(0.05)
                break
            time.sleep(0.02)
        return "allow_once"

    events = HarnessEvents("acp_agent", "acp:native", None)
    req = SimpleNamespace(instruction="", consume_user_inputs=consume)
    try:
        res = run_acp_turn(
            client, "s1", "build", req, events,
            on_permission=on_permission, steering_supported=True,
        )
    finally:
        client.close()
    assert res.text == "perm+steered:adjust build flags"
