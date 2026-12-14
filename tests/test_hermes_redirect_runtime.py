"""Real Hermes SDK: a busy node consumes direct input before its old model reply."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nodes.hermes_agent_node import Node
from src.harness.process_manager import HarnessProcesses
from src.node_storage.state_store import _append_node_pending, _read_json_dict, _write_json_dict


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_HERMES_PYTHON"), reason="Set Hermes environment Python")
@pytest.mark.parametrize("phase", ["model", "tool"])
def test_busy_node_redirects_real_native_model_request(tmp_path, monkeypatch, phase):
    first_started, corrected, release = threading.Event(), threading.Event(), threading.Event()
    requests, errors = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            first_started.set()
            release.wait(20)
            body = b"TOOL_COMPLETED"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload)
            changed = "NEW_USER_CORRECTION" in json.dumps(payload["messages"])
            if changed:
                # The first request is still blocked: the correction must have
                # redirected a live SDK turn, not waited for a completed task.
                if not corrected.is_set() and release.is_set():
                    errors.append("Original response completed before correction")
                corrected.set()
                if phase == "tool":
                    release.set()
            elif phase == "model":
                first_started.set()
                release.wait(20)
            text = "REDIRECT_OK" if changed else "OLD_RESPONSE"
            delta = {"role": "assistant", "content": text}
            if phase == "tool" and not changed:
                delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "blocking-tool", "type": "function",
                    "function": {"name": "terminal", "arguments": json.dumps({"command":
                        f'curl --noproxy "*" --silent http://127.0.0.1:{self.server.server_port}/blocking'})}}]}
            chunks = [
                {"id": "redirect-test", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"id": "redirect-test", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}],
                 "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}},
            ]
            body = ("".join("data: " + json.dumps(item) + "\n\n" for item in chunks) + "data: [DONE]\n\n").encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # Redirect intentionally disconnects the old inference.

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    provider = {"id": "redirect-test", "type": "openai", "model": "test", "models": ["test"],
                "supportmode": ["chat"], "apiKey": "test", "authMode": "api_key",
                "baseUrl": f"http://127.0.0.1:{server.server_port}/v1"}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(provider))
    monkeypatch.setattr("src.harness.adapters.resident.command_argv",
                        lambda _: [os.environ["AGENTPARK_TEST_HERMES_PYTHON"]])
    processes = HarnessProcesses()
    monkeypatch.setattr(HarnessProcesses, "instance", classmethod(lambda cls: processes))
    node_dir = tmp_path / "node"
    node_dir.mkdir()
    config_path = str(node_dir / "config.json")
    _write_json_dict(config_path, {"node_id": "Hermes", "type_id": "hermes_agent_node", "state": "working",
                                  "inflight": {"trace_id": "original"}, "pending": []})

    def send_followup():
        if not first_started.wait(15):
            errors.append("Original inference never started")
            return
        _append_node_pending(config_path, {"trace_id": "correction", "source": "emit", "depth": 0, "from": "Hermes",
            "payload": {"role": "user", "parts": [{"type": "text", "text": "NEW_USER_CORRECTION"}]}})

    sender = threading.Thread(target=send_followup)
    sender.start()
    cancel = threading.Event()
    watchdog = threading.Timer(30, cancel.set)
    watchdog.start()
    try:
        result = Node().on_input("ORIGINAL_REQUEST", {"node_config_path": config_path, "provider_id": "redirect-test",
            "model": "test", "node_instance_id": "Hermes", "graph_id": "test", "cancel_event": cancel})
        assert corrected.is_set()
        assert result["display"] == "REDIRECT_OK"
        assert _read_json_dict(config_path)["pending"] == []
        snapshot_path = next((node_dir / ".harness" / "hermes_agent").glob("*/conversation.json"))
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        assert "NEW_USER_CORRECTION" in json.dumps(snapshot["messages"])
        assert "REDIRECT_OK" in json.dumps(snapshot["messages"])
        assert len(requests) == 2 if phase == "model" else len(requests) >= 2
        assert not errors
    finally:
        release.set()
        cancel.set()
        watchdog.cancel()
        sender.join(3)
        processes.close_all()
        server.shutdown()
        server.server_close()
        server_thread.join(3)
