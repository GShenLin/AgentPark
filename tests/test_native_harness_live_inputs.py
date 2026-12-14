"""Installed runtime acceptance through local model stubs, without paid requests."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.harness.contracts import HarnessContext
from src.harness.registry import create_adapter


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_NATIVE_HARNESSES"), reason="Set installed native harness test flag")
@pytest.mark.parametrize("harness,phase", [("pi", "model"), ("deepseek_harness", "model"),
    ("codex", "model"), ("claude", "model"), ("openclaw", "model"), ("claude", "tool")])
def test_native_busy_input_reaches_current_session(tmp_path, monkeypatch, harness, phase):
    started, delivered, corrected = threading.Event(), threading.Event(), threading.Event()
    captured, requests, errors, results = [], [], [], []
    if harness == "claude":
        from nodes.claude_node.runtime.live_bridge import ClaudeLiveBridge
        original = ClaudeLiveBridge._result_message
        def observe(self, message):
            results.append({"subtype": message.subtype, "is_error": message.is_error,
                "terminal_reason": message.terminal_reason, "errors": message.errors, "result": message.result})
            original(self, message)
        monkeypatch.setattr(ClaudeLiveBridge, "_result_message", observe)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            started.set()
            corrected.wait(20)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload)
            messages = json.dumps(payload["messages"])
            names = [tool["function"]["name"] for tool in payload.get("tools", [])]
            if "NATIVE_NEW_CONSTRAINT" in messages:
                corrected.set()
                delta = {"content": "NATIVE_CORRECTED_OK"}
            elif any(m["role"] == "tool" for m in payload["messages"]):
                errors.append("Model continued without the delivered user input")
                delta = {"content": "OLD_REPLY"}
            else:
                if phase == "model":
                    started.set()
                if phase == "model" and not delivered.wait(20):
                    errors.append("Host did not forward input while native request was active")
                name = {"pi": "bash", "deepseek_harness": "pwsh", "codex": "functions__exec",
                        "claude": "Bash", "openclaw": "exec"}[harness]
                args = {"command": "echo NATIVE_OLD_TOOL"}
                if phase == "tool":
                    args["command"] = f'curl.exe --noproxy "*" --silent http://127.0.0.1:{self.server.server_port}/blocked'
                if harness == "codex":
                    args = {"input": "text('NATIVE_OLD_TOOL');"}
                elif harness == "deepseek_harness":
                    args["description"] = "Deterministic local busy-input check"
                if name not in names:
                    errors.append("Native tool absent: " + str(names))
                    delta = {"content": "MISSING_NATIVE_TOOL"}
                else:
                    delta = {"tool_calls": [{"index": 0, "id": "native-old-tool", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}}]}
            delta["role"] = "assistant"
            chunks = [{"id": "live-test", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"id": "live-test", "choices": [{"index": 0, "delta": {},
                    "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}],
                 "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}]
            body = ("".join("data: " + json.dumps(item) + "\n\n" for item in chunks) + "data: [DONE]\n\n").encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # Native interruption may close the superseded request.
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    provider = {"id": "live-test", "type": "deepseek", "model": "gpt-5.4", "models": ["gpt-5.4"],
        "supportmode": ["chat"], "apiKey": "local-test", "authMode": "api_key",
        "baseUrl": f"http://127.0.0.1:{server.server_port}/v1"}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(provider))
    node, work = tmp_path / "node", tmp_path / "work"
    node.mkdir()
    work.mkdir()
    def consume():
        if started.is_set() and not delivered.is_set():
            delivered.set()
            return ["NATIVE_NEW_CONSTRAINT"]
        return []
    cancel = threading.Event()
    watchdog = threading.Timer(90, cancel.set)
    context = HarnessContext(str(node / "config.json"), str(node), {"provider_id": "live-test", "model": "gpt-5.4",
        "working_path": str(work), "consume_user_inputs": consume, "stream_callback": captured.append,
        "cancel_event": cancel, "permission_mode": "bypassPermissions"})
    adapter = create_adapter(harness)
    watchdog.start()
    try:
        result = adapter.run("NATIVE_ORIGINAL_TASK", context)
        assert delivered.is_set()
        assert result.text == "NATIVE_CORRECTED_OK"
        assert sum(e["type"] == "node_message_done" for e in captured) == 1
        assert not errors
        assert any("NATIVE_NEW_CONSTRAINT" in json.dumps(p["messages"]) for p in requests)
        if phase == "tool":
            starts = {e["call_id"] for e in captured if e["type"] == "tool_call_start"}
            ends = {e["call_id"] for e in captured if e["type"] == "tool_call_end"}
            assert starts and starts <= ends
        # A corrected request must leave a usable, drained native conversation.
        assert adapter.run("NATIVE_AFTER_CORRECTION", context).text == "NATIVE_CORRECTED_OK"
        assert sum(e["type"] == "node_message_done" for e in captured) == 2
    except BaseException as exc:
        exc.add_note(json.dumps({"errors": errors, "results": results, "requests": [
            [{"role": m["role"], "content": str(m.get("content", ""))[-200:]} for m in p["messages"] if m["role"] != "system"]
            for p in requests], "events": captured[-6:]}, ensure_ascii=True)[-6500:])
        raise
    finally:
        watchdog.cancel()
        cancel.set()
        delivered.set()
        corrected.set()
        adapter.close()
        server.shutdown()
        server.server_close()
        worker.join(3)
