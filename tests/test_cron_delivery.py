import json
import threading

import pytest

from nodes.agent_node_config import load_agent_node_run_request
from src.cron.repository import CronRepository
from src.cron.schedule import CreateJob, UpdateJob
from src.message_protocol import build_text_envelope, envelope_text
from src.web_backend.core import BackendCore
from src.web_backend.cron_service import CronService
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_memory_store import append_node_memory_entry, load_recent_node_memory_records
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, list_sessions
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.node_storage.state_store import _dequeue_node_pending_to_working, _finish_node_session_turn, _read_json_dict


@pytest.fixture
def setup_node(tmp_path, monkeypatch):
    graph = tmp_path / "memories" / "default"
    node = graph / "agent"
    node.mkdir(parents=True)
    config_path = node / "config.json"
    config_path.write_text(json.dumps({"node_id": "agent", "type_id": "agent_node", "graph_id": "default"}), encoding="utf-8")
    core = BackendCore()
    monkeypatch.setattr(core.graph_runtime, "_ensure_graph_runner", lambda _: None)
    monkeypatch.setattr(core.graph_runtime, "_wake_graph_runner", lambda _: None)
    monkeypatch.setattr(core.graph_runtime, "_emit_runtime_event", lambda **kw: None)
    repo = CronRepository(graph)
    job = repo.create("agent", CreateJob(name="check", prompt="Original prompt",
        schedule={"kind": "every", "seconds": 60}), "nondeveloper", 1000)
    return core, repo, job, config_path


def execute(core, config, pending, *, session_claimed=False, nodes_dir="nodes"):
    core.graph_runtime._run_single_node_iteration(safe_graph_id="default", entry="agent", cfg={},
        config_path=str(config), pending_item=pending, outgoing={}, nodes_dir=str(nodes_dir), wake_event=threading.Event(),
        session_claimed=session_claimed)


def test_delivery_survives_memory_queue_loss_and_executes_once(setup_node, monkeypatch):
    core, repo, job, config = setup_node
    core.cron_service.poll_graph(config.parent.parent, now=1060)
    core.cron_service.poll_graph(config.parent.parent, now=1061)
    assert len(_read_json_dict(str(config))["pending"]) == 1
    original_session = _read_json_dict(str(config))["pending"][0]["session_id"]
    run_id = repo.pending_runs()[0]["id"]
    runtime_state_memory_store.replace(str(config), {})
    restarted = CronService(core)
    restarted.poll_graph(config.parent.parent, now=1062)
    pending = _dequeue_node_pending_to_working(str(config))
    assert pending["trace_id"] == run_id
    assert pending["session_id"] == original_session != DEFAULT_SESSION_ID
    repo.update("agent", UpdateJob(job_id=job["id"], expected_revision=1, prompt="Updated prompt"), "developer", 1062)
    observed = []

    def fake_run(nodes, kind, message, context, *, persist_input):
        observed.append((envelope_text(message), context["access_role"]))
        return {"message": build_text_envelope("done", role="assistant"), "routes": []}

    monkeypatch.setattr("src.web_backend.graph_node_execution._run_node_logic_with_routes", fake_run)
    execute(core, config, pending)
    assert len(observed) == 1
    assert "Updated prompt" in observed[0][0]
    assert observed[0][1] == "nondeveloper"
    assert repo.list("agent")["recent_runs"][0]["status"] == "completed"
    restarted.poll_graph(config.parent.parent, now=1063)
    assert not _read_json_dict(str(config))["pending"]
    execute(core, config, pending)
    assert len(observed) == 1


def test_paused_queued_run_never_calls_model(setup_node, monkeypatch):
    core, repo, job, config = setup_node
    core.cron_service.poll_graph(config.parent.parent, now=1060)
    repo.update("agent", UpdateJob(job_id=job["id"], expected_revision=1, enabled=False), "developer", 1060)
    monkeypatch.setattr("src.web_backend.graph_node_execution._run_node_logic_with_routes",
                        lambda *a, **kw: pytest.fail("Cancelled schedule executed"))
    execute(core, config, _dequeue_node_pending_to_working(str(config)))
    assert _read_json_dict(str(config)).get("inflight") is None
    assert repo.list("agent")["recent_runs"][0]["status"] == "cancelled"


def test_execution_error_is_visible_without_immediate_retry(setup_node, monkeypatch):
    core, repo, job, config = setup_node
    core.cron_service.poll_graph(config.parent.parent, now=1060)

    def fail(*args, **kwargs):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr("src.web_backend.graph_node_execution._run_node_logic_with_routes", fail)
    execute(core, config, _dequeue_node_pending_to_working(str(config)))
    run = repo.list("agent")["recent_runs"][0]
    assert run["status"] == "failed"
    assert "provider unavailable" in run["error"]
    assert repo.pending_runs() == []


def test_enqueue_failure_retains_outbox_and_error(setup_node, monkeypatch):
    core, repo, job, config = setup_node

    def fail(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr("src.web_backend.node_instance_queue.NodeInstanceQueue.enqueue_session_task", fail)
    core.cron_service.poll_graph(config.parent.parent, now=1060)
    assert repo.pending_runs()[0]["error"] == "RuntimeError: queue unavailable"


def test_service_start_recovers_interrupted_run(setup_node, monkeypatch):
    core, repo, job, config = setup_node
    repo.materialize_due(1060)
    run = repo.pending_runs()[0]
    repo.begin_run(run["id"], "agent", 1060)
    monkeypatch.setattr(core.cron_service, "_run", lambda: None)
    core.cron_service.start()
    core.cron_service.close()
    assert repo.pending_runs()[0]["id"] == run["id"]


def test_each_trigger_has_an_independent_session_and_persists_message_with_attachments(setup_node, monkeypatch, tmp_path):
    core, repo, job, config = setup_node
    uploads = config.parents[2] / "uploads" / "test"
    uploads.mkdir(parents=True)
    image = uploads / "scene.png"
    image.write_bytes(b"image")
    append_node_memory_entry(**resolve_node_storage_paths(str(config)), role="user", message="older conversation")
    observed = []
    working_path = tmp_path / "task-folder"
    working_path.mkdir()
    node_config_service.patch_persistent_fields(str(config), {"provider_id": "test", "working_path": str(tmp_path)})

    def fake_run(nodes, kind, message, context, *, persist_input):
        observed.append(context["session_id"])
        assert context["uses_node_goal"] is False
        run_request = load_agent_node_run_request(context, config_path=str(config))
        assert run_request.setting("working_path") == run_request.working_path == str(working_path)
        text, file = message["parts"]
        assert text["text"] == "Inspect this image"
        assert file["resource"]["uri"] == str(image)
        assert file["resource"]["kind"] == "image"
        return {"message": build_text_envelope("done", role="assistant"), "routes": []}

    monkeypatch.setattr("src.web_backend.graph_node_execution._run_node_logic_with_routes", fake_run)
    for at in (1060, 1120):
        core.cron_service.poll_graph(config.parent.parent, now=at)
        if at == 1060:
            # A later edit of a queued run is reflected in the actual delivery.
            repo.update("agent", UpdateJob(job_id=job["id"], expected_revision=1, prompt="Inspect this image",
                attachments=[{"path": str(image), "name": "scene.png", "kind": "image", "mime": "image/png"}],
                workspace={"path": str(working_path)}), "developer", 1060)
        pending = _dequeue_node_pending_to_working(str(config), parallel_sessions=True)
        execute(core, config, pending, session_claimed=True)
        _finish_node_session_turn(str(config), pending)
        messages = config.parent / "sessions" / pending["session_id"] / "messages.jsonl"
        records = [json.loads(line) for line in messages.read_text(encoding="utf-8").splitlines()]
        assert [record["role"] for record in records] == ["user", "assistant"]
        assert records[0]["parts"][1]["resource"]["kind"] == "image"
    assert len(set(observed)) == 2
    assert {session["id"] for session in list_sessions(str(config))} == {*observed, DEFAULT_SESSION_ID}
    assert [run["status"] for run in repo.list("agent")["recent_runs"]] == ["completed", "completed"]


def test_missing_attachment_fails_visibly_without_calling_model(setup_node, monkeypatch):
    core, repo, job, config = setup_node
    missing = config.parents[2] / "uploads" / "missing.png"
    repo.update("agent", UpdateJob(job_id=job["id"], expected_revision=1,
        attachments=[{"path": str(missing), "name": missing.name, "kind": "image", "mime": "image/png"}]), "developer", 1010)
    core.cron_service.poll_graph(config.parent.parent, now=1060)
    monkeypatch.setattr("src.web_backend.graph_node_execution._run_node_logic_with_routes", lambda *a, **kw: pytest.fail("called model"))
    with pytest.raises(ValueError, match="attachment is missing"):
        execute(core, config, _dequeue_node_pending_to_working(str(config)))
    assert repo.list("agent")["recent_runs"][0]["status"] == "failed"
    assert _read_json_dict(str(config))["state"] == "idle"


@pytest.mark.parametrize("already_committed", [False, True])
def test_cron_input_is_persisted_once_by_delivery_and_not_by_node_runtime(setup_node, tmp_path, already_committed):
    core, repo, job, config = setup_node
    nodes = tmp_path / "nodes"
    nodes.mkdir()
    # Keep the real node loader and BaseNode persistence; replace only the Agent logic.
    (nodes / "agent_node.py").write_text(
        "from nodes.base_node import BaseNode\n"
        "from src.message_protocol import envelope_text\n"
        "class Node(BaseNode):\n"
        "    def on_input(self, message, context):\n"
        "        return self._text_output(envelope_text(message))\n",
        encoding="utf-8",
    )
    core.cron_service.poll_graph(config.parent.parent, now=1060)
    pending = _dequeue_node_pending_to_working(str(config), parallel_sessions=True)
    paths = resolve_node_storage_paths(str(config), pending["session_id"])
    if already_committed:
        append_node_memory_entry(**paths, role="user", message=pending["payload"])
    execute(core, config, pending, nodes_dir=nodes, session_claimed=True)
    _finish_node_session_turn(str(config), pending)

    records = load_recent_node_memory_records(**paths, limit=None)
    assert [record["role"] for record in records] == ["user", "assistant"]
    assert records[0]["id"] == pending["trace_id"]
    assert [envelope_text(record) for record in records] == [job["prompt"], job["prompt"]]
    assert repo.list("agent")["recent_runs"][0]["status"] == "completed"
