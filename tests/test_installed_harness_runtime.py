"""Installed native clients execute child commands, resume inference and persist progress."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.harness.contracts import HarnessContext
from src.harness.registry import create_adapter, descriptor
from src.web_backend.node_runtime_event_sink import NodeRuntimeEventSink


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_NATIVE_HARNESSES"), reason="Set installed native harness test flag")
@pytest.mark.parametrize("harness", ["pi", "deepseek_harness", "codex"])
def test_native_child_command_resumes_parent_and_persists_progress(tmp_path, monkeypatch, harness):
    started = threading.Event()
    requests, errors, captured = [], [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not started.wait(10):
                errors.append("child ran without a parent tool progress event")
            body = b"CHILD_TOOL_DONE"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            p = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tools = {t["function"]["name"]: t["function"] for t in p.get("tools", [])}
            results = [m for m in p["messages"] if m["role"] == "tool"]
            requests.append({"tools": tools, "results": results})
            if results:
                if "CHILD_TOOL_DONE" not in json.dumps(results):
                    errors.append("child output missing: " + json.dumps(results)[-2000:])
                delta = {"content": "ROOT_SUMMARY_OK"}
            else:
                command = f'curl.exe --noproxy "*" --silent http://127.0.0.1:{self.server.server_port}/child'
                name = {"codex": "functions__exec", "deepseek_harness": "pwsh", "pi": "bash"}[harness]
                args = {"input": "text(await tools.exec_command(" + json.dumps({"cmd": command}) + "));"} if harness == "codex" else {"command": command}
                if harness == "deepseek_harness":
                    args["description"] = "Run local child completion test"
                if name not in tools:
                    errors.append("native tool absent: " + str(list(tools)))
                    delta = {"content": "MISSING_NATIVE_TOOL"}
                else:
                    delta = {"content": "NATIVE_PROGRESS", "tool_calls": [{"index": 0, "id": "call-native-command", "type": "function",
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
        config_path=str(node / "config.json"), trace_id="native-command", depth=0, stream_last_text="",
        log_graph_event=lambda *args, **kwargs: None, append_tool_call_entry=lambda *args: None)
    def capture(event):
        captured.append(event)
        sink.handle(event)
        if event["type"] == "tool_call_start":
            started.set()
    cancel = threading.Event()
    watchdog = threading.Timer(60, cancel.set)
    context = HarnessContext(str(node / "config.json"), str(node), {
        "provider_id": "p", "model": "gpt-5.4", "working_path": str(work),
        "permission_mode": "bypassPermissions", "cancel_event": cancel, "stream_callback": capture})
    adapter = create_adapter(harness)
    watchdog.start()
    try:
        result = adapter.run("Run the child command and summarize its result.", context)
        assert not errors, errors
        assert result.text == "ROOT_SUMMARY_OK"
        dialogue = [json.loads(line) for line in (node / "messages.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [row["parts"][0]["text"] for row in dialogue] == ["NATIVE_PROGRESS", "ROOT_SUMMARY_OK"]
        assert len(requests) == 2
        assert sum(e["type"] == "node_message_done" for e in captured) == 1
        records = [json.loads(line) for line in (node / "runtime_events.jsonl").read_text(encoding="utf-8").splitlines()]
        assert any(r["event"] == "tool_call_start" for r in records)
        assert any(r["event"] == "tool_call_end" and r["runtime_event"]["status"] == "completed" for r in records)
        assert any(r["event"] == "node_message_done" and "ROOT_SUMMARY_OK" in r["runtime_event"]["text_preview"] for r in records)
    except BaseException as exc:
        (tmp_path / "requests.json").write_text(json.dumps(requests), encoding="utf-8")
        exc.add_note(json.dumps({"names": list(requests[0]["tools"]) if requests else [],
            "events": captured[-6:]}, ensure_ascii=True)[-4000:])
        raise
    finally:
        watchdog.cancel()
        started.set()
        adapter.close()
        sink.close()
        server.shutdown()
        server.server_close()
        thread.join(2)
