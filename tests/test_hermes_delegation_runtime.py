"""Real Hermes parent/children, local model stub, and the AgentPark event projection."""
import json
import os
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.harness.contracts import HarnessContext
from src.harness.registry import create_adapter
from src.web_backend.node_runtime_event_sink import NodeRuntimeEventSink


@pytest.mark.skipif(not os.environ.get("AGENTPARK_TEST_HERMES_PYTHON"), reason="Set Hermes environment Python")
@pytest.mark.parametrize("work_kind", ["delegation", "terminal"])
def test_real_delegations_wake_parent_and_survive_ack_replay(tmp_path, monkeypatch, work_kind):
    waiting = threading.Event()
    requests = []
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not waiting.wait(15):
                errors.append("parent never waited for background exec")
            body = b"BACKGROUND_EXEC_RESULT"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload)
            messages = payload["messages"]
            user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            user = user if isinstance(user, str) else json.dumps(user)
            tool_results = [m for m in messages if m["role"] == "tool"]
            if user in ("CHILD_ALPHA", "CHILD_BETA"):
                if not waiting.wait(15):
                    errors.append("parent never entered completion wait")
                delta = {"content": user + "_RESULT"}
            elif "CHILD_ALPHA_RESULT" in user or "CHILD_BETA_RESULT" in user or "BACKGROUND_EXEC_RESULT" in user:
                delta = {"content": "SUMMARY_OK: child results received."}
            elif user == "ACK_REPLAY":
                delta = {"content": "REPLAY_OK"}
            elif tool_results:
                if work_kind == "delegation" and not any('"dispatched"' in str(m["content"]) for m in tool_results):
                    errors.append("delegation was not dispatched: " + str(tool_results)[-1000:])
                delta = {"content": "子任务还在进行。"}
            else:
                name = "delegate_task" if work_kind == "delegation" else "terminal"
                args = {"tasks": [{"goal": "CHILD_ALPHA"}, {"goal": "CHILD_BETA"}]} if work_kind == "delegation" else {
                    "command": f'curl --noproxy "*" --silent http://127.0.0.1:{self.server.server_port}/release',
                    "background": True, "notify_on_complete": True}
                delta = {"tool_calls": [{"index": 0, "id": "delegate-one", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}
            delta["role"] = "assistant"
            chunks = [
                {"id": "test", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"id": "test", "choices": [{"index": 0, "delta": {},
                    "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}},
            ]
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
    config = {"id": "p", "type": "openai", "model": "test", "models": ["test"],
        "supportmode": ["chat"], "apiKey": "test", "authMode": "api_key",
        "baseUrl": f"http://127.0.0.1:{server.server_port}/v1"}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: dict(config))
    monkeypatch.setattr("src.harness.adapters.resident.command_argv",
        lambda _: [os.environ["AGENTPARK_TEST_HERMES_PYTHON"]])
    work, node = tmp_path / "work", tmp_path / "node"
    work.mkdir()
    node.mkdir()
    (node / "config.json").write_text("{}", encoding="utf-8")
    sink = NodeRuntimeEventSink(graph_id="test", node_id="Hermes", node_type_id="hermes_agent_node",
        config_path=str(node / "config.json"), trace_id="delegation-test", depth=0, stream_last_text="",
        log_graph_event=lambda *args, **kwargs: None, append_tool_call_entry=lambda *args: None)
    captured = []
    def capture(event):
        captured.append(event)
        sink.handle(event)
        if event["type"] == "tool_call_start" and event["name"] == "delegate_task_completion":
            waiting.set()
    cancel = threading.Event()
    watchdog = threading.Timer(60, cancel.set)
    context = HarnessContext(str(node / "config.json"), str(node), {
        "provider_id": "p", "model": "test", "working_path": str(work),
        "cancel_event": cancel, "stream_callback": capture})
    adapter = create_adapter("hermes_agent")
    watchdog.start()
    try:
        result = adapter.run("PARENT_START", context)
        assert not errors, errors
        assert result.text == "SUMMARY_OK: child results received."
        assert waiting.is_set()
        assert captured[-1]["type"] == "node_message_done"
        assert sum(e["type"] == "node_message_done" for e in captured) == 1
        assert any(e["type"] == "node_message_delta" and "SUMMARY_OK" in e["text"] for e in captured)
        records = [json.loads(line) for line in (node / "runtime_events.jsonl").read_text(encoding="utf-8").splitlines()]
        assert any(r["event"] == "tool_call_start" and
                   r["runtime_event"]["name"] == "delegate_task_completion" for r in records)
        assert any(r["event"] == "node_message_done" and
                   "SUMMARY_OK" in r["runtime_event"]["text_preview"] for r in records)
        path = next((node / ".harness/hermes_agent").glob("*/conversation.json"))
        state = json.loads(path.read_text(encoding="utf-8"))
        assert state["completion_receipts"]
        db_path = path.parent / "home/state.db"
        with closing(sqlite3.connect(db_path)) as db:
            rows = db.execute("select state,delivery_state,delivery_attempts from async_delegations").fetchall()
        if work_kind == "terminal":
            assert any(r.startswith("process:") for r in state["completion_receipts"])
            return
        assert rows and all(r == ("completed", "delivered", 1) for r in rows)
        adapter.close()
        sink.close()

        # Simulate a crash after committing the snapshot receipt but before ack.
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("update async_delegations set delivery_state='pending', delivered_at=NULL")
        before = len(requests)
        assert adapter.run("ACK_REPLAY", context).text == "REPLAY_OK"
        assert len(requests) == before + 1  # restored results do not run the parent twice
        with closing(sqlite3.connect(db_path)) as db:
            assert all(r[0] == "delivered" for r in db.execute("select delivery_state from async_delegations"))
    finally:
        watchdog.cancel()
        waiting.set()
        adapter.close()
        server.shutdown()
        server.server_close()
        thread.join(2)
