"""Protocol and runtime contract tests for ACP _session/steering mid-turn guidance."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

from src.harness.acp_client import AcpClient
from src.harness.acp_controls import supports_steering
from src.harness.acp_host import AcpHostCapabilities
from src.harness.acp_session_state import AcpSessionState, session_supports_steering
from src.harness.acp_turn import run_acp_turn
from src.harness.events import HarnessEvents
from src.harness.process_manager import HarnessProcesses
from src.harness.session_state import resolve_state_directory
from src.node_storage.node_message_delivery import delivery_capability


def _spawn_client(source: str, tmp_path: Path, *, on_client_request=None, on_close=None) -> AcpClient:
    return AcpClient(
        [sys.executable, "-u", "-c", source],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        on_update=lambda _: None,
        on_client_request=on_client_request,
        on_close=on_close,
    )


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"_meta": {"steering": {"supported": True}}}, True),
        ({"_meta": {"steering": {"supported": False}}}, False),
        ({"_meta": {"steering": {"supported": "true"}}}, False),
        ({"_meta": {"steering": {"supported": 1}}}, False),
        ({"_meta": {}}, False),
        ({}, False),
        (None, False),
    ],
)
def test_supports_steering_reads_top_level_meta_strictly(payload, expected):
    assert supports_steering(payload) is expected


def test_acp_steering_injects_without_cancelling_and_preserves_attachments(tmp_path):
    img = tmp_path / "hint.png"
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01\x02\x03\x04"
    img.write_bytes(png_bytes)

    source = """import sys, json
p1 = json.loads(input())
assert p1["method"] == "session/prompt"
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"working..."}}}}), flush=True)
steer = json.loads(input())
assert steer["method"] == "_session/steering", f"unexpected method: {steer}"
assert steer["params"]["sessionId"] == "s1"
assert steer["params"]["_meta"] == {"steering": {"idleBehavior": "promptRequired"}}
blocks = steer["params"]["prompt"]
assert blocks[0]["type"] == "text" and "focus on image" in blocks[0]["text"]
assert blocks[1]["type"] == "image" and blocks[1]["mimeType"] == "image/png"
print(json.dumps({"jsonrpc":"2.0","id":steer["id"],"result":{"outcome":"injected"}}), flush=True)
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":" steered:" + blocks[1]["data"]}}}}), flush=True)
print(json.dumps({"jsonrpc":"2.0","id":p1["id"],"result":{"stopReason":"end_turn"}}), flush=True)
"""
    client = _spawn_client(source, tmp_path)
    sent_steer = False
    ready = threading.Event()

    def consume_envelopes():
        nonlocal sent_steer
        if ready.is_set() and not sent_steer:
            sent_steer = True
            return [
                {
                    "role": "user",
                    "parts": [
                        {"type": "text", "text": "focus on image"},
                        {
                            "type": "resource",
                            "resource": {
                                "uri": str(img),
                                "kind": "image",
                                "mime": "image/png",
                                "name": "hint.png",
                            },
                        },
                    ],
                }
            ]
        return []

    emitted = []
    events = HarnessEvents("acp_agent", "acp:native", emitted.append)
    orig_delta = events.text_delta

    def on_delta(text):
        ready.set()
        return orig_delta(text)

    events.text_delta = on_delta
    req = SimpleNamespace(instruction="", consume_user_envelopes=consume_envelopes)
    try:
        result = run_acp_turn(
            client,
            "s1",
            "start",
            req,
            events,
            prompt_capabilities={"image": True},
            steering_supported=True,
        )
    finally:
        client.close()

    expected_b64 = base64.b64encode(png_bytes).decode("ascii")
    assert result.text == f"working... steered:{expected_b64}"
    assert sent_steer is True


def test_acp_steering_drains_prompt_required_after_turn_end_race_and_reprompts(tmp_path):
    source = """import sys, json
p1 = json.loads(input())
assert p1["method"] == "session/prompt"
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"first-reply"}}}}), flush=True)
steer = json.loads(input())
assert steer["method"] == "_session/steering"
# Simulate wire race: prompt 1 completes BEFORE the steering response arrives.
print(json.dumps({"jsonrpc":"2.0","id":p1["id"],"result":{"stopReason":"end_turn"}}), flush=True)
print(json.dumps({"jsonrpc":"2.0","id":steer["id"],"result":{"outcome":"promptRequired","reason":"noRunningTurn"}}), flush=True)
p2 = json.loads(input())
assert p2["method"] == "session/prompt"
p2_text = p2["params"]["prompt"][0]["text"]
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"fallback:" + p2_text}}}}), flush=True)
print(json.dumps({"jsonrpc":"2.0","id":p2["id"],"result":{"stopReason":"end_turn"}}), flush=True)
"""
    client = _spawn_client(source, tmp_path)
    batches = iter([["nudge-1"], ["nudge-2"], [], []])
    ready = threading.Event()

    def consume():
        if not ready.is_set():
            return []
        return next(batches, [])

    emitted = []
    events = HarnessEvents("acp_agent", "acp:native", emitted.append)
    orig_delta = events.text_delta

    def on_delta(text):
        ready.set()
        return orig_delta(text)

    events.text_delta = on_delta
    req = SimpleNamespace(instruction="", consume_user_inputs=consume)
    try:
        result = run_acp_turn(client, "s1", "start", req, events, steering_supported=True)
    finally:
        client.close()

    assert result.text == "fallback:nudge-1\n\nnudge-2"
    committed = [e["text"] for e in emitted if e.get("type") == "node_assistant_message_committed"]
    assert committed == ["first-reply", "fallback:nudge-1\n\nnudge-2"]


def test_acp_steering_keeps_host_terminal_running_while_sending_steer(tmp_path):
    source = """import sys, json
p1 = json.loads(input())
assert p1["method"] == "session/prompt"
print(json.dumps({"jsonrpc":"2.0","id":"tc","method":"terminal/create","params":{"command":sys.executable,"args":["-c","import time; time.sleep(0.35); print('DONE')"]}}), flush=True)
tid = json.loads(input())["result"]["terminalId"]
print(json.dumps({"jsonrpc":"2.0","id":"tw","method":"terminal/wait_for_exit","params":{"terminalId":tid}}), flush=True)
steer = None
wait_resp = None
while steer is None or wait_resp is None:
    msg = json.loads(input())
    if msg.get("method") == "_session/steering":
        steer = msg
    elif msg.get("id") == "tw":
        wait_resp = msg
    else:
        raise AssertionError(f"Unexpected frame during steering terminal wait: {msg}")
assert wait_resp["result"]["exitCode"] == 0
print(json.dumps({"jsonrpc":"2.0","id":steer["id"],"result":{"outcome":"injected"}}), flush=True)
steer_text = steer["params"]["prompt"][0]["text"]
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"kept-terminal:" + steer_text}}}}), flush=True)
print(json.dumps({"jsonrpc":"2.0","id":p1["id"],"result":{"stopReason":"end_turn"}}), flush=True)
"""
    host = AcpHostCapabilities(tmp_path)
    client = _spawn_client(source, tmp_path, on_client_request=host.handle_request, on_close=host.close)
    ready = threading.Event()
    sent = False

    def consume():
        nonlocal sent
        if ready.is_set() and not sent:
            sent = True
            return ["keep going and summarize"]
        return []

    timer = threading.Timer(0.1, ready.set)
    timer.start()
    try:
        events = HarnessEvents("acp_agent", "acp:native", None)
        req = SimpleNamespace(instruction="", consume_user_inputs=consume)
        result = run_acp_turn(client, "s1", "run cmd", req, events, host=host, steering_supported=True)
    finally:
        timer.cancel()
        client.close()

    assert result.text == "kept-terminal:keep going and summarize"


def test_acp_steering_rejects_unexpected_outcome_and_rpc_error(tmp_path):
    bad_outcome = """import sys, json
p1 = json.loads(input())
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"hi"}}}}), flush=True)
steer = json.loads(input())
print(json.dumps({"jsonrpc":"2.0","id":steer["id"],"result":{"outcome":"startedNewTurn"}}), flush=True)
"""
    client = _spawn_client(bad_outcome, tmp_path)
    ready = threading.Event()
    sent = False

    def consume():
        nonlocal sent
        if ready.is_set() and not sent:
            sent = True
            return ["nudge"]
        return []

    events = HarnessEvents("acp_agent", "acp:native", None)
    orig_delta = events.text_delta
    events.text_delta = lambda text: (ready.set(), orig_delta(text))[1]
    req = SimpleNamespace(instruction="", consume_user_inputs=consume)
    try:
        with pytest.raises(RuntimeError, match="Unsupported ACP steering outcome"):
            run_acp_turn(client, "s1", "start", req, events, steering_supported=True)
    finally:
        client.close()

    rpc_error = """import sys, json
p1 = json.loads(input())
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"hi"}}}}), flush=True)
steer = json.loads(input())
print(json.dumps({"jsonrpc":"2.0","id":steer["id"],"error":{"code":-32601,"message":"Method not found"}}), flush=True)
"""
    client2 = _spawn_client(rpc_error, tmp_path)
    ready2 = threading.Event()
    sent2 = False

    def consume2():
        nonlocal sent2
        if ready2.is_set() and not sent2:
            sent2 = True
            return ["nudge"]
        return []

    events2 = HarnessEvents("acp_agent", "acp:native", None)
    orig_delta2 = events2.text_delta
    events2.text_delta = lambda text: (ready2.set(), orig_delta2(text))[1]
    req2 = SimpleNamespace(instruction="", consume_user_inputs=consume2)
    try:
        with pytest.raises(RuntimeError, match="ACP _session/steering failed"):
            run_acp_turn(client2, "s1", "start", req2, events2, steering_supported=True)
    finally:
        client2.close()


def test_acp_delivery_capability_reflects_live_and_persisted_steering(tmp_path, monkeypatch):
    config = {"type_id": "acp_agent_node", "acp_config": {"target": "opencode", "selections": {}}}
    session_dir = tmp_path / "node-a"
    session_dir.mkdir()

    assert delivery_capability(config)["mode"] == "interrupt"
    assert delivery_capability(config, acp_steering_supported=True)["mode"] == "steer"
    assert session_supports_steering(session_dir, config) is False
    # Read-only check must not create .harness directories.
    assert not (session_dir / ".harness").exists()

    harness_root = session_dir / ".harness" / "acp_agent" / "opencode"
    harness_root.mkdir(parents=True)
    state_dir = resolve_state_directory(harness_root, previous_binding=["native", "", str(tmp_path), ""])
    AcpSessionState(target_id="opencode", session_id="s-1", steering_supported=True).save(state_dir)
    assert session_supports_steering(session_dir, config) is True

    AcpSessionState(target_id="opencode", session_id="s-1", steering_supported=False).save(state_dir)
    assert session_supports_steering(session_dir, config) is False

    fake_adapter = SimpleNamespace(
        session_state=AcpSessionState(target_id="opencode", session_id="s-1", steering_supported=True)
    )
    monkeypatch.setattr(HarnessProcesses.instance(), "peek_adapter", lambda d: fake_adapter if Path(d) == session_dir else None)
    assert session_supports_steering(session_dir, config) is True
