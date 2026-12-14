"""Native subagent completion, parent continuation, and AgentPark persistence."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.harness.contracts import HarnessContext
from src.harness.registry import create_adapter, descriptor
from src.web_backend.node_runtime_event_sink import NodeRuntimeEventSink
from src.runtime_cancellation import CancellationRequested


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_NATIVE_HARNESSES"), reason="Set installed native harness test flag")
@pytest.mark.parametrize("harness", ["deepseek_harness", "codex"])
@pytest.mark.parametrize("finish", ["complete", "cancel"])
def test_native_subagent_wakes_parent_and_persists_summary(tmp_path, monkeypatch, harness, finish):
    waiting = threading.Event()
    release_child = threading.Event()
    requests, errors, captured = [], [], []
    raw_events = []
    if harness == "codex":
        from nodes.codex_node.runtime.live_bridge import CodexLiveBridge
        original = CodexLiveBridge.handle
        def observe(self, event):
            raw_events.append(event)
            original(self, event)
        monkeypatch.setattr(CodexLiveBridge, "handle", observe)
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            p = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = p["messages"]
            user = "\n".join(m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
                             for m in messages if m["role"] == "user")
            results = [m for m in messages if m["role"] == "tool"]
            requests.append({"user": user[-1500:], "results": results})
            if "CHILD_NATIVE_DONE" in user:
                delta = {"content": "ROOT_SUMMARY_OK"}
            elif "CHILD_NATIVE_WORK" in user:
                if not waiting.wait(15):
                    errors.append("parent did not enter its waiting phase")
                if finish == "cancel":
                    release_child.wait(10)
                delta = {"content": "CHILD_NATIVE_DONE"}
            elif results:
                delta = {"content": "PARENT_WAITING"}
            else:
                name = "subagent" if harness == "deepseek_harness" else "collaboration__spawn_agent"
                args = {"description": "native child test", "prompt": "CHILD_NATIVE_WORK"} if harness == "deepseek_harness" else {
                    "task_name": "native_test", "message": "CHILD_NATIVE_WORK", "fork_turns": "none"}
                delta = {"tool_calls": [{"index": 0, "id": "call-native-child", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}
            delta["role"] = "assistant"
            chunks = [{"id": "test", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"id": "test", "choices": [{"index": 0, "delta": {},
                    "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}]
            body = ("".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    provider = {"id": "p", "type": "deepseek", "model": "gpt-5.4", "models": ["gpt-5.4"],
        "supportmode": ["chat"], "apiKey": "test", "authMode": "api_key",
        "baseUrl": f"http://127.0.0.1:{server.server_port}/v1"}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(provider))
    node, work = tmp_path / "node", tmp_path / "work"
    node.mkdir()
    work.mkdir()
    sink = NodeRuntimeEventSink(graph_id="test", node_id=harness, node_type_id=descriptor(harness).node_type,
        config_path=str(node / "config.json"), trace_id="native-subagent", depth=0, stream_last_text="",
        log_graph_event=lambda *args, **kwargs: None, append_tool_call_entry=lambda *args: None)
    def capture(event):
        captured.append(event)
        sink.handle(event)
        if event["type"] == "node_message_delta" and "PARENT_WAITING" in event.get("text", ""):
            waiting.set()
            if finish == "cancel":
                cancel.set()
    cancel = threading.Event()
    watchdog = threading.Timer(60, cancel.set)
    context = HarnessContext(str(node / "config.json"), str(node), {
        "provider_id": "p", "model": "gpt-5.4", "working_path": str(work),
        "permission_mode": "bypassPermissions", "cancel_event": cancel, "stream_callback": capture})
    adapter = create_adapter(harness)
    watchdog.start()
    try:
        if finish == "cancel":
            with pytest.raises(CancellationRequested):
                adapter.run("PARENT_NATIVE_WORK", context)
            assert waiting.is_set()
            assert not any(e["type"] == "node_message_done" for e in captured)
            return
        result = adapter.run("PARENT_NATIVE_WORK", context)
        assert not errors, errors
        assert result.text == "ROOT_SUMMARY_OK"
        assert waiting.is_set()
        assert sum(e["type"] == "node_message_done" for e in captured) == 1
        records = [json.loads(line) for line in (node / "runtime_events.jsonl").read_text(encoding="utf-8").splitlines()]
        if harness == "codex":
            assert any(r["runtime_event"].get("stage") == "codex_subagent_started" for r in records)
            assert any(r["runtime_event"].get("stage") == "codex_subagent_completed" for r in records)
            turns = [e["params"]["turn"] for e in raw_events if e["method"] == "turn/started"]
            assert len(turns) == 2 and turns[1]["rootTurnId"] == turns[0]["id"]
        else:
            assert any(r["event"] == "tool_call_start" for r in records)
        assert any(r["event"] == "node_message_done" and "ROOT_SUMMARY_OK" in r["runtime_event"]["text_preview"] for r in records)
    except BaseException as exc:
        exc.add_note(json.dumps({"requests": requests, "events": captured[-10:]}, ensure_ascii=True)[-7000:])
        raise
    finally:
        watchdog.cancel()
        waiting.set()
        release_child.set()
        adapter.close()
        sink.close()
        server.shutdown()
        server.server_close()
        thread.join(2)
