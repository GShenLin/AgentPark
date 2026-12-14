"""Native Claude CLI background agents through the production adapter and event sink."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.harness.claude_sdk import ensure_sdk_on_path

ensure_sdk_on_path()
pytest.importorskip("claude_agent_sdk")
from nodes.claude_node.runtime.live_bridge import ClaudeLiveBridge
from src.harness.contracts import HarnessContext
from src.harness.registry import create_adapter
from src.web_backend.node_runtime_event_sink import NodeRuntimeEventSink


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_CLAUDE"), reason="Set AGENTPARK_TEST_CLAUDE for native CLI")
def test_native_claude_background_agent_continues_and_persists_progress(tmp_path, monkeypatch):
    parent_returned = threading.Event()
    requests, errors, native_results, captured = [], [], [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            p = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = p["messages"]
            user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            user = user if isinstance(user, str) else json.dumps(user)
            tools = [m for m in messages if m["role"] == "tool"]
            names = [t["function"]["name"] for t in p.get("tools", [])]
            requests.append({"user": user[-800:], "tools": tools, "names": names})
            if "CHILD_NATIVE_DONE" in user:
                delta = {"content": "ROOT_SUMMARY_OK"}
            elif "CHILD_NATIVE_WORK" in user:
                if not parent_returned.wait(20):
                    errors.append("parent did not return its first result while child was live")
                delta = {"content": "CHILD_NATIVE_DONE"}
            elif tools:
                delta = {"content": "PARENT_WAITING"}
            else:
                if "Agent" not in names:
                    errors.append("native Agent tool unavailable: " + str(names))
                delta = {"tool_calls": [{"index": 0, "id": "call-native-child", "type": "function",
                    "function": {"name": "Agent", "arguments": json.dumps({"description": "native child test",
                        "prompt": "CHILD_NATIVE_WORK", "subagent_type": "general-purpose", "run_in_background": True})}}]}
            delta["role"] = "assistant"
            chunks = [{"id": "native-test", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"id": "native-test", "choices": [{"index": 0, "delta": {},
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

    original = ClaudeLiveBridge._result_message
    def observe_result(self, message):
        native_results.append(message.result)
        if message.result == "PARENT_WAITING":
            parent_returned.set()
        original(self, message)
    monkeypatch.setattr(ClaudeLiveBridge, "_result_message", observe_result)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    provider = {"id": "p", "type": "deepseek", "model": "test-model", "models": ["test-model"],
        "supportmode": ["chat"], "apiKey": "test", "authMode": "api_key",
        "baseUrl": f"http://127.0.0.1:{server.server_port}/v1"}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(provider))
    node, work = tmp_path / "node", tmp_path / "work"
    node.mkdir()
    work.mkdir()
    sink = NodeRuntimeEventSink(graph_id="test", node_id="Claude", node_type_id="claude_node",
        config_path=str(node / "config.json"), trace_id="native-claude", depth=0, stream_last_text="",
        log_graph_event=lambda *args, **kwargs: None, append_tool_call_entry=lambda *args: None)
    def capture(event):
        captured.append(event)
        sink.handle(event)
    cancel = threading.Event()
    watchdog = threading.Timer(60, cancel.set)
    context = HarnessContext(str(node / "config.json"), str(node), {
        "provider_id": "p", "model": "test-model", "working_path": str(work),
        "cancel_event": cancel, "stream_callback": capture})
    adapter = create_adapter("claude")
    watchdog.start()
    try:
        result = adapter.run("PARENT_NATIVE_WORK", context)
        assert not errors, errors
        assert native_results == ["PARENT_WAITING", "ROOT_SUMMARY_OK"]
        assert result.text == "ROOT_SUMMARY_OK"
        assert sum(e["type"] == "node_message_done" for e in captured) == 1
        records = [json.loads(line) for line in (node / "runtime_events.jsonl").read_text(encoding="utf-8").splitlines()]
        assert any(r["runtime_event"].get("stage") == "claude_task_started" for r in records)
        assert any(r["runtime_event"].get("stage") == "claude_task_notification" for r in records)
        assert any(r["event"] == "node_message_done" and "ROOT_SUMMARY_OK" in r["runtime_event"]["text_preview"] for r in records)
    except BaseException as exc:
        exc.add_note(json.dumps({"requests": requests, "native_results": native_results,
            "events": captured[-8:]}, ensure_ascii=True)[-16000:])
        raise
    finally:
        watchdog.cancel()
        parent_returned.set()
        adapter.close()
        sink.close()
        server.shutdown()
        server.server_close()
        thread.join(2)
