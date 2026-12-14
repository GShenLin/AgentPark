import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue

from fastapi.testclient import TestClient

from scripts.report_message_send import summarize
from src.config_loader import ConfigLoader
from src.node_storage import runtime_paths
from src.web_backend.facade import WebBackendFacade


@contextmanager
def responses_fixture(received):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            path = self.path
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.put((path, request, time.time_ns() / 1_000_000))
            output = {"type": "message", "role": "assistant", "id": "msg_fixture", "status": "completed",
                      "content": [{"type": "output_text", "text": "fixture reply", "annotations": []}]}
            events = [
                {"type": "response.created", "response": {"id": "resp_fixture", "output": []}},
                {"type": "response.output_text.delta", "delta": "fixture reply"},
                {"type": "response.completed", "response": {"id": "resp_fixture", "output": [output]}},
            ]
            body = [f"data: {json.dumps(event)}\n\n".encode() for event in events]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(sum(map(len, body))))
            self.end_headers()
            for index, block in enumerate(body):
                if index == 1:
                    time.sleep(0.05)
                self.wfile.write(block)
                self.wfile.flush()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join(timeout=5)


def trace_rows(path: Path, trace_id: str) -> list[dict]:
    if not path.exists():
        return []
    return [row for line in path.read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line)).get("trace_id") == trace_id]


def test_emit_cold_runner_traces_through_real_curl_to_first_text(tmp_path, monkeypatch):
    received = Queue()
    graph_dir = tmp_path / "memories" / "timing"
    node_dir = graph_dir / "probe"
    node_dir.mkdir(parents=True)
    (graph_dir / "config.json").write_text('{"id":"timing","output_routes":{}}', encoding="utf-8")
    (node_dir / "config.json").write_text(json.dumps({"node_id": "probe", "type_id": "agent_node",
                                                    "provider_id": "timing-provider", "model": "model-fixture"}), encoding="utf-8")
    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(graph_dir.parent))
    monkeypatch.setattr(runtime_paths, "_get_runtime_root", lambda: str(tmp_path))
    monkeypatch.setattr(runtime_paths, "_get_resource_root", lambda: str(Path(__file__).resolve().parents[1]))
    monkeypatch.setattr("src.access_policy.get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr("src.workspace_settings.get_workspace_root", lambda: str(tmp_path))
    with responses_fixture(received) as base_url:
        provider = {"type": "openai", "model": "model-fixture", "supportmode": ["chat"], "baseUrl": base_url,
                    "responsesApi": True, "stream": True, "apiKey": "fixture-key", "maxRetries": 0}

        def provider_config(_loader, provider_id):
            assert provider_id == "timing-provider"
            return dict(provider)

        monkeypatch.setattr(ConfigLoader, "get_provider_config", provider_config)
        facade = WebBackendFacade()
        app = facade.build()
        trace_id = "test-send-trace"
        text = "synthetic timing message"
        try:
            client = TestClient(app, client=("127.0.0.1", 12345))
            assert "timing" not in facade.core.graph_runners
            response = client.post("/api/graphs/timing/emit", json={"from_id": "probe", "payload": text, "trace_id": trace_id})
            assert response.status_code == 200, response.text
            assert response.json()["trace_id"] == trace_id and response.json()["queued"] is True
            runtime_log = node_dir / "runtime_events.jsonl"
            for _ in range(200):
                rows = trace_rows(graph_dir / "runner.events.jsonl", trace_id)
                if any(row["event"] == "executor_task_finished" for row in rows):
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("timed out waiting for the executor")
            by_event = {row["event"]: row for row in rows}
            runtime = trace_rows(runtime_log, trace_id)
            notices = {row["runtime_event"].get("stage"): row for row in runtime if row["event"] == "runtime_notice"}
            assert not received.empty(), notices["node_run_summary"]
            path, body, received_at = received.get_nowait()
            assert path == "/v1/responses"
            assert body["input"][-1]["content"] == [{"type": "input_text", "text": text}]
            assert body["stream"] is True
            commit = by_event["node_input_committed"]
            prep = next(row for row in runtime if row["event"] == "agent_preparation")
            first = [row for row in runtime if row["event"] == "node_first_output_delta"]
            assert len(first) == 1 and first[0]["runtime_event"] == {}
            assert commit["duration_ms"] > 0 and by_event["emit_enqueued"]["admission_ms"] > 0
            assert prep["runtime_event"]["durations_ms"]["history_load_and_projection"] > 0
            stamps = [by_event[stage]["at_epoch_ms"] for stage in ("emit_enqueued", "executor_task_submitted", "node_dequeue", "node_input_committed")]
            stamps.extend([prep["at_epoch_ms"], notices["openai_responses_request_start"]["at_epoch_ms"], received_at,
                           notices["curl_stream_first_byte"]["at_epoch_ms"], first[0]["at_epoch_ms"]])
            assert stamps == sorted(stamps)
            report = summarize(graph_dir, trace_id)
            assert report["input_commit_ms"] == commit["duration_ms"]
            assert report["stages"]["first_stream_body_bytes"]["since_enqueued_ms"] < report["stages"]["first_output_delta"]["since_enqueued_ms"]
            assert text not in json.dumps(report)
            print("loopback fixture ms:", [round(t - stamps[0], 1) for t in stamps])
        finally:
            state = facade.core.graph_runners.get("timing")
            if state is not None:
                state.stop.set()
                state.wake.set()
                state.scheduler_thread.join(timeout=5)
