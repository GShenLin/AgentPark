"""Exercise native OpenClaw requester yielding with a local model endpoint."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.harness.contracts import HarnessContext
from src.harness.registry import create_adapter


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_OPENCLAW_ENTRY"), reason="Set installed OpenClaw entry")
def test_openclaw_yield_waits_for_child_report(tmp_path, monkeypatch):
    yielded = threading.Event()
    requests = []
    errors = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            p = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = p["messages"]
            user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            user = user if isinstance(user, str) else json.dumps(user)
            requests.append({"user": user[:300], "tools": [str(m["content"])[:600] for m in messages if m["role"] == "tool"]})
            tools = [m for m in messages if m["role"] == "tool"]
            if "CHILD_NATIVE_DONE" in json.dumps(messages):
                delta = {"content": "ROOT_SUMMARY_OK"}
            elif "CHILD_NATIVE_WORK" in user:
                if not yielded.wait(15):
                    errors.append("parent did not yield")
                delta = {"content": "CHILD_NATIVE_DONE"}
            else:
                name = "sessions_yield" if tools else "tool_call"
                args = {"acknowledgment": "WAITING"} if tools else {
                    "id": "sessions_spawn", "args": {"task": "CHILD_NATIVE_WORK", "mode": "run"}}
                delta = {"tool_calls": [{"index": 0, "id": "call-" + str(len(requests)), "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}
            delta["role"] = "assistant"
            data = [
                {"id": "test", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"id": "test", "choices": [{"index": 0, "delta": {},
                    "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]},
            ]
            body = ("".join("data: " + json.dumps(r) + "\n\n" for r in data) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    provider = {"id": "p", "type": "deepseek", "model": "test-model", "models": ["test-model"],
        "supportmode": ["chat"], "apiKey": "test", "authMode": "api_key",
        "baseUrl": f"http://127.0.0.1:{server.server_port}/v1"}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(provider))
    node = tmp_path / "node"
    node.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    events = []
    def capture(e):
        events.append(e)
        if e.get("name") == "sessions_yield" and e["type"] == "tool_call_start":
            yielded.set()
    context = HarnessContext(str(node / "config.json"), str(node), {
        "provider_id": "p", "model": "test-model", "working_path": str(work),
        "stream_callback": capture})
    cancel = threading.Event()
    context.values["cancel_event"] = cancel
    watchdog = threading.Timer(60, cancel.set)
    watchdog.start()
    adapter = create_adapter("openclaw")
    try:
        result = adapter.run("PARENT_NATIVE_WORK", context)
        assert not errors, errors
        assert result.text == "ROOT_SUMMARY_OK", (result.text, requests)
        assert events[-1]["type"] == "node_message_done"
    except BaseException as exc:
        exc.add_note(json.dumps(requests[-4:])[:3000])
        raise
    finally:
        watchdog.cancel()
        yielded.set()
        adapter.close()
        server.shutdown()
        server.server_close()
        thread.join(2)
