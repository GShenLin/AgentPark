import json
from pathlib import Path
from threading import Event

from src.config_loader import ConfigLoader
from src.providers import create_agent
from src.providers.responses_runtime_methods import ResponsesRuntimeMethods
from src.node_storage import runtime_paths
from src.web_backend.graph_runner_runtime import _GraphRunnerWakeSignal
from src.web_backend.graph_runner_state import GraphExecutor, GraphRunnerState
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_mid_turn_inputs import consume_mid_turn_user_inputs
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_message_queue import queue_app, read, submit


def test_queued_turn_does_not_replay_completed_turns_tool_audit(queue_app, monkeypatch):
    client, app, path = queue_app
    runtime = app.state.test_core.graph_runtime
    runtime_state_memory_store.replace(path, {"state": "idle"})
    node_config_service.patch_persistent_fields(path, {"provider_id": "queue-test"})
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: str(Path(__file__).resolve().parents[1] / "nodes"))
    monkeypatch.setattr(runtime, "_ensure_node_runtime_ports", lambda _graph, _node, _path, cfg: cfg)
    provider = {
        "type": "openai", "supportmode": ["chat"], "responsesApi": True,
        "baseUrl": "https://queue.test/v1", "apiKey": "test", "model": "test",
        "toolResultSubmissionMaxChars": 50000,
    }
    monkeypatch.setattr(ConfigLoader, "get_provider_config", lambda *_: dict(provider))
    monkeypatch.setattr(ConfigLoader, "get_provider_catalog", lambda *_: {"queue-test": provider})

    def create_test_agent(*args, **kwargs):
        agent = create_agent(*args, **kwargs)
        agent.tools.register_external_tool({"type": "function", "function": {
            "name": "queue_test_probe", "description": "Return old-turn evidence.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        }}, lambda: {"status": "success", "evidence": "OLD_TOOL_EVIDENCE"})
        return agent

    monkeypatch.setattr("src.providers.create_agent", create_test_agent)
    entered, release = Event(), Event()
    requests = []
    answers = iter(["splitter finished", "canvas finished", "final answer"])

    def model_request(_self, *, payload_json, **_):
        request = json.loads(payload_json)["input"]
        requests.append(request)
        if len(requests) == 1:
            entered.set()
            assert release.wait(10)
            output = [{"type": "function_call", "name": "queue_test_probe", "call_id": "call-queue-test",
                       "id": "fc-queue-test", "arguments": "{}"}]
        else:
            output = [{"type": "message", "content": [{"type": "output_text", "text": next(answers)}]}]
        return {"id": f"resp-{len(requests)}", "output": output}

    monkeypatch.setattr(ResponsesRuntimeMethods, "_send_responses_request", model_request)
    runner = GraphRunnerState(None, Event(), _GraphRunnerWakeSignal(), GraphExecutor("work"))
    submit(client, "Fix splitter")
    try:
        runtime._run_scheduler_batch("work", runner)
        assert entered.wait(5)
        second, third = [submit(client, text) for text in ("Change canvas gestures", "Check keyboard shortcuts")]
        assert consume_mid_turn_user_inputs(path) == []
        assert [item["id"] for item in read(client)["items"]] == [second["id"], third["id"]]
        release.set()
        for index in range(3):
            if index:
                runtime._run_scheduler_batch("work", runner)
            for task in list(runner.active_tasks.values()):
                task.future.result(timeout=10)
    finally:
        release.set()
        for task in list(runner.active_tasks.values()):
            task.future.result(timeout=10)

    assert len(requests) == 4
    assert any(item["type"] == "function_call_output" and item["call_id"] == "call-queue-test"
               and "OLD_TOOL_EVIDENCE" in item["output"] for item in requests[1])
    for request, next_message, previous_answer in zip(
            requests[2:], ("Change canvas gestures", "Check keyboard shortcuts"),
            ("splitter finished", "canvas finished"), strict=True):
        assert request[-1]["role"] == "user"
        assert request[-1]["content"] == [{"type": "input_text", "text": next_message}]
        serialized = json.dumps(request)
        assert serialized.count(next_message) == 1
        assert previous_answer in serialized
        assert "OLD_TOOL_EVIDENCE" not in serialized
        assert "call-queue-test" not in serialized
    history = Path(path).with_name("messages.jsonl").read_text(encoding="utf-8")
    assert "OLD_TOOL_EVIDENCE" in history
