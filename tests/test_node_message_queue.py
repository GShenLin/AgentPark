"""Public queue API and execution admission races, without calling a model."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.message_protocol import build_text_envelope
from src.node_storage.node_message_delivery import IMMEDIATE_MODES, persist_delivered_message
from src.node_storage.node_mid_turn_inputs import consume_mid_turn_user_inputs
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.node_storage.state_store import _dequeue_node_pending_to_working


@pytest.fixture
def queue_app(tmp_path, monkeypatch):
    import src.access_policy as access_policy
    from src.web_backend.facade import WebBackendFacade
    from src.node_storage import runtime_paths
    from src.web_backend.graph_runner_runtime import GraphRunnerRuntime
    directory = tmp_path / "memories" / "work"
    node = directory / "node"
    node.mkdir(parents=True)
    (directory / "config.json").write_text(json.dumps({"id": "work", "name": "Work", "output_routes": {}}), encoding="utf-8")
    path = node / "config.json"
    path.write_text(json.dumps({"node_id": "node", "graph_id": "work", "name": "node", "type_id": "agent_node"}), encoding="utf-8")
    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(tmp_path / "memories"))
    monkeypatch.setattr(runtime_paths, "_get_runtime_root", lambda: str(tmp_path))
    monkeypatch.setattr(access_policy, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(GraphRunnerRuntime, "_ensure_graph_runner", lambda *args: None)
    monkeypatch.setattr(GraphRunnerRuntime, "_wake_graph_runner", lambda *args: None)
    facade = WebBackendFacade()
    app = facade.build()
    app.state.test_core = facade.core
    client = TestClient(app, client=("127.0.0.1", 12345))
    runtime_state_memory_store.replace(str(path), {"state": "working", "inflight": {"payload": build_text_envelope("original"), "_access_role": "developer"}})
    return client, app, str(path)


QUEUE_URL = "/api/nodes/instances/node/message-queue"


@pytest.fixture
def managed_skills(queue_app, tmp_path, monkeypatch):
    from nodes import agent_skill_loader
    from src.capabilities import registry
    from src.config_loader import ConfigLoader
    from src.node_storage import runtime_paths
    from src.web_backend.skills_api import SkillsApi

    _, app, path = queue_app
    project, user, extra = (tmp_path / directory for directory in ("project", "user", "custom"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))

    def write(root, reference, name):
        folder = root / reference
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} description\n---\n", encoding="utf-8")

    write(project, "example", "Example")
    write(user, "example", "Shadowed")
    write(user, "group/review", "Review")
    write(extra, "writing", "Writing")
    write(tmp_path / "codex/skills", ".system/skill-creator", "Skill Creator")
    api = SkillsApi(root=project, workspace=tmp_path, user_root=user)
    api.roots.add(str(extra))
    app.state.test_core.skills_api = api

    def skill_roots():
        return tuple(source["path"] for source in api.roots.sources())

    monkeypatch.setattr(agent_skill_loader, "configured_skill_sources", lambda *_: api.roots.sources())
    monkeypatch.setattr(agent_skill_loader, "default_skill_roots", skill_roots)
    monkeypatch.setattr(registry, "default_skill_roots", skill_roots)
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: str(Path(__file__).resolve().parents[1] / "nodes"))
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    Path(path).write_text(json.dumps({**cfg, "provider_id": "test", "skills": ["example"]}), encoding="utf-8")
    modes = ["chat"]
    provider = {"supportmode": modes}
    monkeypatch.setattr(ConfigLoader, "get_provider_config", lambda *_: provider)
    monkeypatch.setattr(ConfigLoader, "get_provider_catalog", lambda *_: {"test": provider})
    return modes


def read(client):
    response = client.get(QUEUE_URL, params={"graph_id": "work"})
    assert response.status_code == 200, response.text
    return response.json()


def submit(client, text):
    response = client.post("/api/graphs/work/emit", json={"from_id": "node", "payload": text})
    assert response.status_code == 200, response.text
    return read(client)["items"][-1]


def change(client, item, action, **extra):
    return client.post(QUEUE_URL + "/" + item["id"], params={"graph_id": "work"},
                       json={"action": action, "revision": item["revision"], **extra})


def test_busy_messages_wait_and_only_selected_message_is_released(queue_app):
    client, _, path = queue_app
    first, second, third = [submit(client, text) for text in ("first", "second", "third")]
    summary = client.get('/api/nodes/instances/configs?graph_id=work&view=board').json()
    assert summary['nodes'][0]['pending_count'] == 3
    assert consume_mid_turn_user_inputs(path) == []
    assert not Path(path).with_name("messages.jsonl").exists()
    from scripts.report_message_send import summarize
    report = summarize(Path(path).parent.parent, first["message"]["trace_id"])
    assert report["stages"]["enqueued"]["since_enqueued_ms"] == 0
    assert report["stages"]["executor_entered"] is None
    assert report["input_commit_ms"] is None
    assert change(client, second, "send_now").status_code == 200
    delivered = consume_mid_turn_user_inputs(path)
    assert [item["queue_id"] for item in delivered] == [second["id"]]
    assert [item["id"] for item in read(client)["items"]] == [first["id"], third["id"]]
    assert consume_mid_turn_user_inputs(path) == []
    assert change(client, second, "delete").status_code == 409
    history = Path(path).with_name("messages.jsonl").read_text(encoding="utf-8")
    assert "second" in history and "first" not in history and "third" not in history


def test_queue_edit_delete_and_release_survive_runtime_loss(queue_app):
    from src.node_storage.node_config_store import NodeConfigStore
    client, app, path = queue_app
    kept = submit(client, "before edit")
    deleted = submit(client, "remove permanently")
    kept = change(client, kept, "edit", text="编辑后的待发内容").json()["items"][0]
    assert change(client, deleted, "delete").status_code == 200
    assert change(client, kept, "send_now").status_code == 200
    expected = read(client)["items"]
    runtime_state_memory_store.clear(path)
    assert read(client)["items"] == expected
    assert len(expected) == 1 and expected[0]["delivery"] == "immediate"
    assert expected[0]["message"]["parts"][0]["text"] == "编辑后的待发内容"
    picked = NodeConfigStore().dequeue_pending_to_working(path, runtime_owner_id=app.state.test_core.runtime_owner_id)
    assert picked["queue_id"] == kept["id"]
    # A message already handed to execution is no longer waiting after restart.
    runtime_state_memory_store.clear(path)
    assert read(client)["items"] == []


def test_startup_wakes_the_graph_with_restored_waiting_messages(queue_app, monkeypatch):
    client, app, path = queue_app
    item = submit(client, "resume queued work")
    runtime = app.state.test_core.graph_runtime
    woken = []
    monkeypatch.setattr(runtime, "_ensure_graph_runner", lambda graph: woken.append(("ensure", graph)))
    monkeypatch.setattr(runtime, "_wake_graph_runner", lambda graph: woken.append(("wake", graph)))
    summary = runtime._recover_node_runtime_state_on_startup()
    assert summary["graphs_woken"] == 1
    assert woken == [("ensure", "work"), ("wake", "work")]
    assert [entry["id"] for entry in read(client)["items"]] == [item["id"]]
    assert "inflight" not in runtime_state_memory_store.snapshot(path)


def test_edit_keeps_attachments_and_identity_and_deleted_text_never_reaches_history(queue_app):
    client, _, path = queue_app
    envelope = build_text_envelope("old", role="user")
    resource = {"type": "resource", "resource": {"kind": "image", "uri": "C:/image.png", "name": "image.png"}}
    envelope["parts"].append(resource)
    first = submit(client, envelope)
    removed = submit(client, "remove me")
    updated = change(client, first, "edit", text="new").json()["items"][0]
    assert updated["id"] == first["id"] and updated["revision"] == 2
    assert updated["message"]["parts"][1]["resource"]["uri"] == resource["resource"]["uri"]
    assert change(client, first, "delete").status_code == 409
    assert change(client, removed, "delete").status_code == 200
    runtime_state_memory_store.update(path, lambda state: (state.update(state="idle"), state.pop("inflight", None)))
    picked = _dequeue_node_pending_to_working(path)
    assert persist_delivered_message(path, picked) is True
    assert persist_delivered_message(path, picked) is False
    lines = Path(path).with_name("messages.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["parts"][0]["text"] == "new"
    assert read(client)["items"] == []


def test_explicit_skill_selection_can_be_released_mid_turn_and_requires_developer(queue_app, managed_skills):
    client, app, path = queue_app
    selection = {"type": "meta", "meta": {"requested_skills": ["group/review"]}}
    message = build_text_envelope("use the selection", role="user")
    message["parts"].append(selection)
    item = submit(client, message)
    assert json.loads(Path(path).read_text(encoding="utf-8"))["skills"] == ["example"]
    edited = change(client, item, "edit", text="new instructions").json()["items"][0]
    assert edited["message"]["parts"][-1] == selection
    assert consume_mid_turn_user_inputs(path) == []
    assert change(client, edited, "send_now").status_code == 200
    delivered = consume_mid_turn_user_inputs(path)
    assert len(delivered) == 1
    assert delivered[0]["payload"]["parts"][-1] == selection
    assert delivered[0]["payload"]["parts"][0]["text"] == "new instructions"
    assert consume_mid_turn_user_inputs(path) == []
    assert read(client)["items"] == []
    remote = TestClient(app, client=("10.0.0.9", 12345), headers={"X-AgentPark-Client-Id": "queue-remote", "X-AgentPark-Username": "Remote"})
    assert remote.post("/api/graphs/work/emit", json={"from_id": "node", "payload": message}).status_code == 403
    assert remote.post("/api/mobile/pcs/local/graphs/work/nodes/node/messages", json={"message": message}).status_code == 403
    assert remote.get("/api/nodes/instances/node/skill-choices?graph_id=work").status_code == 403


def test_skill_choices_use_all_managed_sources_instead_of_node_config(queue_app, managed_skills):
    client, _, _ = queue_app
    url = "/api/nodes/instances/node/skill-choices?graph_id=work&session_id=default"
    result = client.get(url)
    assert result.status_code == 200, result.text
    assert result.json() == {"skills": [
        {"reference": "example", "name": "Example", "description": "Example description", "source": "project"},
        {"reference": "group/review", "name": "Review", "description": "Review description", "source": "user"},
        {"reference": ".system/skill-creator", "name": "Skill Creator", "description": "Skill Creator description", "source": "codex"},
        {"reference": "writing", "name": "Writing", "description": "Writing description", "source": "custom"},
    ]}
    managed_skills[:] = ["image_generation"]
    assert client.get(url).json() == {"skills": []}


def test_node_working_path_skills_are_shared_by_chat_and_settings(queue_app, managed_skills, tmp_path):
    client, app, path = queue_app
    graph_path = Path(path).parent.parent / "config.json"
    graph_workspace, node_workspace = (tmp_path / name for name in ("Graph Workspace", "Node Workspace"))
    for workspace, reference, name in (
        (graph_workspace, "graph-skill", "Graph Skill"),
        (node_workspace, "game/local-skill", "Node Skill"),
        (node_workspace, "example", "Do not shadow"),
    ):
        folder = workspace / ".agents" / "skills" / reference
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Local test\n---\n", encoding="utf-8")

    invalid = node_workspace / ".agents/skills/no-frontmatter"
    invalid.mkdir()
    (invalid / "SKILL.md").write_text("Not a valid skill", encoding="utf-8")
    graph_cfg = json.loads(graph_path.read_text(encoding="utf-8"))
    graph_path.write_text(json.dumps({**graph_cfg, "working_path": str(graph_workspace)}), encoding="utf-8")
    config_path = Path(path)
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    cfg["working_path"] = str(node_workspace)
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    other = config_path.parent.parent / "other"
    other.mkdir()
    (other / "config.json").write_text(json.dumps({**cfg, "working_path": "", "node_id": "other"}), encoding="utf-8")

    def choices(node):
        response = client.get(f"/api/nodes/instances/{node}/skill-choices", params={"graph_id": "work"})
        assert response.status_code == 200, response.text
        return {item["reference"]: item for item in response.json()["skills"]}

    template_url = "/api/nodes/templates/agent_node"
    template_query = {"node_id": "node", "graph_id": "work", "provider_id": "test"}

    def settings(**overrides):
        response = client.get(template_url, params={**template_query, **overrides})
        assert response.status_code == 200, response.text
        return {item["value"]: item for item in response.json()["schema"]["skills"]["options"]}

    options = choices("node")
    assert options["game/local-skill"] == {"name": "Node Skill", "description": "Local test",
                                            "reference": "game/local-skill", "source": "node_workspace"}
    assert options["example"]["name"] == "Example"
    assert not {"graph-skill", "no-frontmatter"} & options.keys()
    assert "graph-skill" in choices("other") and "game/local-skill" not in choices("other")
    assert settings()["game/local-skill"]["source"] == "node_workspace"
    assert settings()["example"]["source"] == "project"
    assert settings()[".system/skill-creator"]["source"] == "codex"
    assert "no-frontmatter" not in settings()
    assert settings(working_path="")["graph-skill"]["source"] == "node_workspace"
    assert "game/local-skill" not in settings(remote_enabled=True)
    assert "game/local-skill" not in settings(node_id="")

    message = build_text_envelope("use workspace skill", role="user")
    message["parts"].append({"type": "meta", "meta": {"requested_skills": ["game/local-skill"]}})
    submit(client, message)
    assert client.post("/api/graphs/work/emit", json={"from_id": "other", "payload": message}).status_code == 422
    assert client.post("/api/mobile/pcs/local/graphs/work/nodes/node/messages",
                       json={"message": message}).status_code == 200

    remote = TestClient(app, client=("10.0.0.9", 12345), headers={"X-AgentPark-Client-Id": "remote",
                                                               "X-AgentPark-Username": "Remote"})
    assert remote.get(template_url, params=template_query).status_code == 403


def test_knowledge_choice_does_not_grant_library_access(queue_app, managed_skills):
    client, app, path = queue_app
    folder = app.state.test_core.skills_api.roots.project / "knowledge"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: knowledge\ndescription: Search mounted libraries\n---\n", encoding="utf-8")
    url = "/api/nodes/instances/node/skill-choices?graph_id=work"
    options = client.get(url).json()["skills"]
    assert next(skill for skill in options if skill["reference"] == "knowledge")["unavailable"] == "knowledge_required"
    message = build_text_envelope("search", role="user")
    message["parts"].append({"type": "meta", "meta": {"requested_skills": ["knowledge"]}})
    rejected = client.post("/api/graphs/work/emit", json={"from_id": "node", "payload": message})
    assert rejected.status_code == 422, rejected.text
    assert "Mount a knowledge library" in rejected.text
    assert read(client)["items"] == []
    assert "knowledge_ids" not in json.loads(Path(path).read_text(encoding="utf-8"))


@pytest.mark.parametrize("endpoint,key", [
    ("/api/graphs/work/emit", "payload"),
    ("/api/mobile/pcs/local/graphs/work/nodes/node/messages", "message"),
])
def test_unmanaged_reference_is_rejected_before_enqueue(queue_app, managed_skills, endpoint, key):
    client, _, path = queue_app
    message = build_text_envelope("hello", role="user")
    message["parts"].append({"type": "meta", "meta": {"requested_skills": ["group/review", "not-managed"]}})
    result = client.post(endpoint, json={"from_id": "node", key: message})
    assert result.status_code == 422, result.text
    assert "not-managed" in result.text
    assert read(client)["items"] == []
    assert json.loads(Path(path).read_text(encoding="utf-8"))["skills"] == ["example"]


@pytest.mark.parametrize("node_type, expected", [(key, value[0]) for key, value in IMMEDIATE_MODES.items()] + [("antigravity_node", "unsupported"), ("echo_node", "unsupported")])
def test_capability_and_release_for_every_node_type(queue_app, node_type, expected):
    client, _, path = queue_app
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    config["type_id"] = node_type
    Path(path).write_text(json.dumps(config), encoding="utf-8")
    item = submit(client, "correction")
    assert read(client)["capability"]["mode"] == expected
    response = change(client, item, "send_now")
    assert response.status_code == (409 if expected == "unsupported" else 200)
    assert bool(consume_mid_turn_user_inputs(path)) == (expected != "unsupported")


def test_competing_edits_have_one_winner(queue_app):
    client, _, _ = queue_app
    item = submit(client, "original")
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda text: change(client, item, "edit", text=text), ["one", "two"]))
    assert sorted(response.status_code for response in responses) == [200, 409]


def test_claim_racing_delete_never_both_succeed(queue_app):
    client, _, path = queue_app
    item = submit(client, "race")
    runtime_state_memory_store.update(path, lambda state: (state.update(state="idle"), state.pop("inflight", None)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        claim = pool.submit(_dequeue_node_pending_to_working, path)
        delete = pool.submit(change, client, item, "delete")
        picked, response = claim.result(), delete.result()
    assert (picked is None and response.status_code == 200) or (picked and response.status_code == 409)


def test_remote_users_can_only_see_and_modify_their_own_messages(queue_app):
    client, app, path = queue_app
    local_item = submit(client, "local private text")
    remote = TestClient(app, client=("10.0.0.9", 12345), headers={"X-AgentPark-Client-Id": "queue-remote", "X-AgentPark-Username": "Remote"})
    assert read(remote)["items"] == []
    assert change(remote, local_item, "delete").status_code == 404
    remote_item = submit(remote, "remote text")
    assert change(remote, remote_item, "send_now").status_code == 409
    assert change(remote, remote_item, "edit", text="remote edited").status_code == 200
    assert len(read(client)["items"]) == 2


def test_mobile_messages_share_the_queue_and_do_not_prepopulate_history(queue_app):
    client, _, path = queue_app
    response = client.post("/api/mobile/pcs/local/graphs/work/nodes/node/messages", json={"message": "mobile text", "trace_id": "mobile-id"})
    assert response.status_code == 200, response.text
    assert len(read(client)["items"]) == 1
    assert consume_mid_turn_user_inputs(path) == []
    assert not Path(path).with_name("messages.jsonl").exists()
    repeat = client.post("/api/mobile/pcs/local/graphs/work/nodes/node/messages", json={"message": "mobile text", "trace_id": "mobile-id"})
    assert repeat.status_code == 200 and repeat.json()["duplicate"] is True
    assert len(read(client)["items"]) == 1


@pytest.mark.parametrize("node_type", ["agent_node", "codex_node"])
def test_node_sessions_keep_work_history_and_stop_in_the_selected_turn(queue_app, monkeypatch, node_type):
    from threading import Event
    from src.node_stream_protocol import build_node_message_delta, build_node_response_started
    from src.runtime_cancellation import raise_if_cancel_requested
    from src.web_backend import create_app
    from src.web_backend import graph_node_execution
    from src.node_storage import runtime_paths
    from src.web_backend.graph_runner_runtime import _GraphRunnerWakeSignal
    from src.web_backend.graph_runner_state import GraphExecutor, GraphRunnerState
    from src.node_storage.node_config_service import node_config_service

    client, app, path = queue_app
    core = app.state.test_core
    completion_events = []
    core.graph_events.subscribe(completion_events.append)
    node_config_service.patch_persistent_fields(path, {"type_id": node_type})
    runtime_state_memory_store.replace(path, {"state": "idle"})
    sessions = "/api/nodes/instances/node/sessions"
    graph = {"graph_id": "work"}

    def new(title):
        response = client.post(sessions, params=graph, json={"title": title})
        assert response.status_code == 200, response.text
        return response.json()["id"]

    def emit(session_id, text):
        return client.post("/api/graphs/work/emit", json={"from_id": "node", "session_id": session_id, "payload": text})

    def read_session(session_id, resource, *, reader=client):
        result = reader.get(f"{sessions}/{session_id}/{resource}", params=graph)
        assert result.status_code == 200, result.text
        return result.json()

    def session_rows(reader=client):
        result = reader.get(sessions, params=graph)
        assert result.status_code == 200, result.text
        return {row["id"]: row for row in result.json()["sessions"]}

    alpha, beta = new("A"), new("B")
    assert set(session_rows()) == {"default", alpha, beta}
    assert emit("does-not-exist", "bad").status_code == 404
    assert client.patch(f"{sessions}/{beta}", params=graph, json={"title": "Task B"}).json()["title"] == "Task B"

    alpha_started, beta_started, follow_up_started = Event(), Event(), Event()
    release_alpha, release_beta = Event(), Event()
    consume_inputs = {}

    def fake_node(_nodes, _kind, message, context, *, persist_input):
        consume_inputs[context["session_id"]] = context["consume_pending_user_inputs"]
        callback = context["stream_callback"]
        callback(build_node_response_started([message["id"]], input_trace_id=context["task_id"]))
        text = "A live" if context["session_id"] == alpha else "B answer"
        callback(build_node_message_delta(text, text, force=True))
        if context["session_id"] == beta:
            beta_started.set()
            assert release_beta.wait(5)
        elif message["parts"][0]["text"] == "A next turn":
            follow_up_started.set()
        else:
            alpha_started.set()
            assert release_alpha.wait(5)
        raise_if_cancel_requested(context["cancel_event"])
        return {"message": build_text_envelope(text, role="assistant"), "routes": []}

    monkeypatch.setattr(graph_node_execution, "_run_node_logic_with_routes", fake_node)
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: "test-nodes")
    monkeypatch.setattr(core.graph_runtime, "_ensure_node_runtime_ports", lambda _graph, _node, _path, cfg: cfg)

    runner = GraphRunnerState(None, Event(), _GraphRunnerWakeSignal(), GraphExecutor("work"))

    response = emit(alpha, "A question")
    assert response.status_code == 200, response.text
    turn_id = response.json()["trace_id"]
    try:
        core.graph_runtime._run_scheduler_batch("work", runner)
        assert alpha_started.wait(3)
        assert {sid for sid, row in session_rows().items() if row["processing"]} == {alpha}
        assert read_session(alpha, "live")["live_message"] == "A live"
        assert read_session(beta, "history")["messages"] == []
        assert read_session("default", "live")["node_state"] == "idle"
        assert emit(alpha, "A follow-up").status_code == 200
        beta_response = emit(beta, "B question")
        assert beta_response.status_code == 200
        queue = client.get(QUEUE_URL, params={**graph, "session_id": beta}).json()
        assert len(queue["items"]) == 1 and queue["state"] == "idle"
        core.graph_runtime._run_scheduler_batch("work", runner)
        assert beta_started.wait(3)
        assert {sid for sid, row in session_rows().items() if row["processing"]} == {alpha, beta}
        assert session_rows()[beta]["unread_completion_id"] is None
        assert not follow_up_started.is_set()
        assert read_session(beta, "live")["active_turn_id"] == beta_response.json()["trace_id"]
        assert read_session(beta, "live")["live_message"] == "B answer"
        alpha_queue = client.get(QUEUE_URL, params={**graph, "session_id": alpha}).json()["items"]
        queued = alpha_queue[0]
        released = client.post(f"{QUEUE_URL}/{queued['id']}", params={**graph, "session_id": alpha},
                               json={"action": "send_now", "revision": queued["revision"]})
        assert released.status_code == 200
        assert consume_inputs[beta]() == []
        assert consume_mid_turn_user_inputs(path) == []
        assert emit(alpha, "A next turn").status_code == 200
        assert [item["payload"]["parts"][0]["text"] for item in consume_inputs[alpha]()] == ["A follow-up"]
        assert read(client)["items"] == []
        assert client.patch(f"{sessions}/{beta}", params=graph, json={"archived": True}).status_code == 409
        assert client.post(f"{sessions}/{beta}/stop", params=graph, json={"turn_id": turn_id}).status_code == 409
        assert client.post(f"{sessions}/{alpha}/stop", params=graph, json={"turn_id": turn_id}).status_code == 200
        release_alpha.set()
        next(task for task in runner.active_tasks.values() if task.trace_id == turn_id).future.result(timeout=3)
        assert read_session(beta, "live")["node_state"] == "working"
        core.graph_runtime._run_scheduler_batch("work", runner)
        assert follow_up_started.wait(3)
    finally:
        release_alpha.set()
        release_beta.set()
        for task in list(runner.active_tasks.values()):
            task.future.result(timeout=5)

    assert runtime_state_memory_store.snapshot(path)["state"] == "idle"
    assert "A question" in json.dumps(read_session(alpha, "history")["messages"])
    assert "A follow-up" in json.dumps(read_session(alpha, "history")["messages"])
    assert "B question" not in json.dumps(read_session(alpha, "history")["messages"])
    reopened = TestClient(create_app(), client=("127.0.0.1", 12345))
    beta_history = json.dumps(read_session(beta, "history", reader=reopened)["messages"])
    assert "B question" in beta_history and "B answer" in beta_history and "A question" not in beta_history
    receipt = session_rows(reopened)[beta]["unread_completion_id"]
    assert receipt and not session_rows(reopened)[beta]["processing"]
    assert read_session(beta, "live", reader=reopened)["unread_completion_id"] == receipt
    assert session_rows()["default"]["unread_completion_id"] is None
    assert session_rows()[alpha]["unread_completion_id"]
    read_url = f"{sessions}/{beta}/read"
    assert client.post(read_url, params=graph, json={"completion_id": "invalid"}).status_code == 422
    assert client.post(read_url, params=graph, json={"completion_id": "1" * 32}).status_code == 200
    assert session_rows()[beta]["unread_completion_id"] == receipt
    read_response = client.post(read_url, params=graph, json={"completion_id": receipt})
    assert read_response.status_code == 200
    read_cursor = read_response.json()["read_completion_cursor"]
    assert read_cursor["sequence"] == 1
    beta_events = [event for event in completion_events if event.get("session_id") == beta]
    assert next(event for event in beta_events if event["event"] == "work_persisted_alert")["completion_cursor"] == read_cursor
    assert beta_events[-1]["event"] == "node_session_read"
    assert beta_events[-1]["completion_cursor"] == read_cursor
    assert beta_events[-1]["node_runtime"]["has_unread_session"] is True  # Alpha is still unread.
    assert session_rows(reopened)[beta]["unread_completion_id"] is None
    assert session_rows(reopened)[beta]["read_completion_cursor"] == read_cursor
    assert session_rows()[alpha]["unread_completion_id"]  # Reading B must not clear A.
    assert emit(beta, "B next turn").status_code == 200
    core.graph_runtime._run_scheduler_batch("work", runner)
    for task in list(runner.active_tasks.values()):
        task.future.result(timeout=5)
    new_receipt = session_rows()[beta]["unread_completion_id"]
    assert new_receipt and new_receipt != receipt
    stale_read = client.post(read_url, params=graph, json={"completion_id": receipt})
    assert stale_read.status_code == 200
    assert stale_read.json()["read_completion_cursor"] == read_cursor
    assert session_rows()[beta]["unread_completion_id"] == new_receipt
    next_alert = [event for event in completion_events if event["event"] == "work_persisted_alert"
                  and event["session_id"] == beta][-1]
    assert next_alert["completion_cursor"] == {**read_cursor, "sequence": 2}
    assert read_session("default", "history")["messages"] == []
    assert client.patch(f"{sessions}/{beta}", params=graph, json={"archived": True}).json()["archived"] is True
    assert emit(beta, "archived send").status_code == 409


def test_node_stop_keeps_cancelling_until_all_parallel_claims_settle(queue_app):
    from src.node_storage.state_store import _cancel_node_work, _finish_node_session_turn

    client, _, path = queue_app
    runtime_state_memory_store.replace(path, {"state": "idle"})
    session = client.post("/api/nodes/instances/node/sessions", params={"graph_id": "work"}, json={}).json()["id"]
    submit(client, "default work")
    assert client.post("/api/graphs/work/emit", json={"from_id": "node", "session_id": session, "payload": "session work"}).status_code == 200
    first = _dequeue_node_pending_to_working(path, parallel_sessions=True)
    second = _dequeue_node_pending_to_working(path, parallel_sessions=True)
    assert first and second and _cancel_node_work(path)["cleared_inflight"]
    _finish_node_session_turn(path, first)
    state = runtime_state_memory_store.snapshot(path)
    assert state["state"] == "working" and state["_stop_requested"]
    assert list(state["inflight_sessions"]) == [session]
    _finish_node_session_turn(path, second)
    state = runtime_state_memory_store.snapshot(path)
    assert state["state"] == "idle"
    assert not any(key in state for key in ("inflight", "inflight_sessions", "_stop_requested"))


@pytest.mark.parametrize("first_session", [False, True])
def test_untitled_session_uses_first_accepted_user_message_and_preserves_manual_title(queue_app, first_session):
    client, _, _ = queue_app
    graph = {"graph_id": "work"}
    sessions = "/api/nodes/instances/node/sessions"

    def new():
        response = client.post(sessions, params=graph, json={})
        assert response.status_code == 200, response.text
        return response.json()["id"]

    def send(session_id, payload):
        response = client.post("/api/graphs/work/emit", json={"from_id": "node", "session_id": session_id, "payload": payload})
        assert response.status_code == 200, response.text
        return response.json()

    automatic, manual, attachment = ("default" if first_session else new()), new(), new()
    assert send(automatic, "  修复关卡\n  角色掉落  ")["session_title"] == "修复关卡 角色掉落"
    assert send(automatic, "这是第二条消息")["session_title"] == "修复关卡 角色掉落"
    # Saving even the placeholder as the manual title protects it from later sends.
    result = client.patch(f"{sessions}/{manual}", params=graph, json={"title": "新会话"})
    assert result.status_code == 200 and result.json()["title_source"] == "manual"
    assert "session_title" not in send(manual, "不能覆盖手动名称")
    envelope = {"role": "user", "parts": [{"type": "resource", "resource": {"kind": "file", "uri": "C:/private/example.txt"}}]}
    assert send(attachment, envelope)["session_title"] == "附件消息"
    saved = {row["id"]: row["title"] for row in client.get(sessions, params=graph).json()["sessions"]}
    assert saved[automatic] == "修复关卡 角色掉落"
    assert saved[manual] == "新会话"
    assert saved[attachment] == "附件消息"


def test_existing_first_session_uses_oldest_archived_user_message(queue_app):
    from src.node_storage.node_memory_records import write_jsonl_records

    client, _, path = queue_app
    directory = Path(path).parent
    older = directory / "archive" / "2020-01-01" / "messages.jsonl"
    older.parent.mkdir(parents=True)
    write_jsonl_records(str(older), [
        build_text_envelope("早期自动回复", role="assistant"),
        build_text_envelope("  最早的\n 用户消息  ", role="user"),
    ])
    write_jsonl_records(str(directory / "messages.jsonl"), [build_text_envelope("较新的用户消息", role="user")])
    url = "/api/nodes/instances/node/sessions"
    graph = {"graph_id": "work"}
    original = client.get(url, params=graph).json()["sessions"][0]
    assert original["title"] == "最早的 用户消息"
    assert original["title_source"] == "automatic"
    assert client.patch(f"{url}/default", params=graph, json={"title": "我命名的会话"}).status_code == 200
    assert client.get(url, params=graph).json()["sessions"][0]["title"] == "我命名的会话"


def test_archiving_first_session_keeps_history_and_routes_unaddressed_work(queue_app):
    from src.node_storage.node_message_delivery import persist_delivered_message
    from src.node_storage.state_store import _append_node_pending

    client, app, path = queue_app
    graph = {"graph_id": "work"}
    sessions = "/api/nodes/instances/node/sessions"

    def archive(session_id, value=True):
        return client.patch(f"{sessions}/{session_id}", params=graph, json={"archived": value})

    assert archive("default").status_code == 409  # running, even without a trace ID
    runtime_state_memory_store.replace(path, {"state": "idle"})
    explicit = {"from_id": "node", "session_id": "default", "payload": "原来会话的内容"}
    assert client.post("/api/graphs/work/emit", json=explicit).status_code == 200
    assert archive("default").status_code == 409  # pending
    assert persist_delivered_message(path, _dequeue_node_pending_to_working(path))
    runtime_state_memory_store.replace(path, {"state": "idle"})
    assert archive("default").json()["archived"] is True
    assert client.post("/api/graphs/work/emit", json=explicit).status_code == 409
    user_session = client.post(sessions, params=graph, json={"title": "独立聊天"}).json()["id"]

    def enqueue_cron():
        assert _append_node_pending(path, {"source": "cron", "payload": build_text_envelope("定时执行")})

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: enqueue_cron(), range(2)))
    successor = runtime_state_memory_store.snapshot(path)["pending"][0]["session_id"]
    assert successor not in {user_session, "default"}
    assert {item["session_id"] for item in runtime_state_memory_store.snapshot(path)["pending"]} == {successor}
    assert archive(successor).status_code == 409
    assert archive("default", False).json()["archived"] is False
    assert client.post("/api/graphs/work/emit", json={"from_id": "node", "payload": "后续未指定消息"}).status_code == 200
    assert runtime_state_memory_store.snapshot(path)["pending"][-1]["session_id"] == successor
    assert read(client)["items"][0]["message"]["parts"][0]["text"] == "后续未指定消息"
    assert app.state.test_core.session_live_outputs.get("work", successor)["event_type"] == "node_input"
    assert persist_delivered_message(path, runtime_state_memory_store.snapshot(path)["pending"][-1])
    implicit_history = client.get("/api/nodes/instances/node/memory", params=graph).json()["messages"]
    assert [message["parts"][0]["text"] for message in implicit_history] == ["后续未指定消息"]
    original = client.get(f"{sessions}/default/history", params=graph).json()["messages"]
    assert [message["parts"][0]["text"] for message in original] == ["原来会话的内容"]
    assert client.post("/api/graphs/work/emit", json=explicit).status_code == 200
    assert runtime_state_memory_store.snapshot(path)["pending"][-1]["session_id"] == "default"
    runtime_state_memory_store.replace(path, {"state": "idle"})
    assert archive(successor).json()["archived"] is True
    enqueue_cron()
    assert runtime_state_memory_store.snapshot(path)["pending"][0]["session_id"] not in {"default", successor, user_session}


def test_voice_uses_selected_conversation_for_history_delegation_and_transcript(queue_app, monkeypatch):
    from types import SimpleNamespace
    from src.providers.voice_provider import VoiceCall
    from src.voice_settings import VoiceSettings
    from src.web_backend import create_app
    from src.node_storage.node_execution_context import resolve_node_storage_paths
    from src.node_storage.node_memory_store import append_node_memory_entry

    client, _, path = queue_app
    graph = {"graph_id": "work"}
    node = "/api/nodes/instances/node"
    conversation_id = client.post(f"{node}/sessions", params=graph, json={"title": "Voice"}).json()["id"]
    for session, text in (("default", "Default-only text"), (conversation_id, "Voice-only text")):
        paths = resolve_node_storage_paths(path, session)
        append_node_memory_entry(paths["memory_path"], paths["messages_path"], "user", build_text_envelope(text))

    monkeypatch.setattr("src.web_backend.node_voice.node_voice_settings", lambda _: VoiceSettings(provider_id="test"))
    monkeypatch.setattr("src.web_backend.node_voice.ConfigLoader.get_provider_config", lambda *_: {})

    async def create_call(_config, _sdp, context, _settings, **_options):
        assert "Voice-only text" in context and "Default-only text" not in context
        return VoiceCall("v=0\r\nm=audio 9 test\r\n", "fake", "openai-realtime-v4")

    monkeypatch.setattr("src.web_backend.node_voice.voice_provider", lambda _: SimpleNamespace(
        transport="webrtc", protocol="openai-realtime-v4", validate=lambda _: None, server_media=False,
        delegation=True, node_owned_dialogue=False, create_call=create_call,
    ))
    offer = {"sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n", "protocols": ["openai-realtime-v4"]}
    response = client.post(f"{node}/voice", params={**graph, "conversation_id": conversation_id}, json=offer)
    assert response.status_code == 200, response.text
    call = f"{node}/voice/{response.json()['session_id']}"
    context = client.get(f"{call}/context", params={**graph, "after": ""}).json()
    assert [message["parts"][0]["text"] for message in context["messages"]] == ["Voice-only text"]
    task = client.post(f"{call}/tasks", params=graph, json={"delegation_id": "1", "text": "Voice task"})
    assert task.status_code == 200, task.text
    pending = runtime_state_memory_store.snapshot(path)["pending"]
    assert pending[-1]["session_id"] == conversation_id
    assert pending[-1]["trace_id"] == task.json()["request_id"]

    restarted = TestClient(create_app(), client=("127.0.0.1", 12345))
    transcript = {"status": "ended", "duration_ms": 100, "lines": [{
        "role": "user", "text": "Scoped transcript", "offset_ms": 0, "incomplete": False,
    }]}
    result = restarted.post(f"{call}/finish", params=graph, json=transcript)
    assert result.status_code == 200, result.text
    assert restarted.post(f"{call}/finish", params=graph, json=transcript).json() == result.json()
    history = restarted.get(f"{node}/sessions/{conversation_id}/history", params=graph).json()["messages"]
    assert [entry["id"] for entry in history].count(result.json()["record_id"]) == 1
    original = restarted.get(f"{node}/sessions/default/history", params=graph).json()["messages"]
    assert "Scoped transcript" not in json.dumps(original)


def test_group_feedback_and_help_enter_same_message_queue_and_support_send_now(queue_app):
    client, app, path = queue_app
    core = app.state.test_core

    # Member sends mid-task help and task feedback while leader session is busy.
    help_env = build_text_envelope("[组员中途求助]\n任务 ID: d1\n需要协助", role="user")
    help_env["parts"].append({"type": "meta", "meta": {"group_task_help": {"group_id": "g1", "dispatch_id": "d1"}}})
    core.node_ops.enqueue_node_instance_pending(
        "node",
        {
            "payload": help_env,
            "source": "group_task_help",
            "from": "member1",
            "trace_id": "group-help-1",
            "idempotency_key": "group-task-help:1",
            "_access_role": "developer",
            "session_id": "default",
        },
        graph_id="work",
    )
    feedback_env = build_text_envelope("[组员任务结果反馈]\n任务 ID: d1\n全部通过", role="user")
    feedback_env["parts"].append({"type": "meta", "meta": {"group_task_feedback": {"group_id": "g1", "dispatch_id": "d1"}}})
    core.node_ops.enqueue_node_instance_pending(
        "node",
        {
            "payload": feedback_env,
            "source": "group_task_feedback",
            "from": "member1",
            "trace_id": "group-feedback-1",
            "idempotency_key": "group-task-feedback:1",
            "_access_role": "developer",
            "session_id": "default",
        },
        graph_id="work",
    )

    # Both appear in the leader's message queue UI alongside user messages, in arrival order.
    user_item = submit(client, "用户随后补充的消息")
    items = read(client)["items"]
    assert len(items) == 3
    assert [item["delivery"] for item in items] == ["queue", "queue", "queue"]
    assert "[组员中途求助]" in items[0]["message"]["parts"][0]["text"]
    assert "[组员任务结果反馈]" in items[1]["message"]["parts"][0]["text"]
    assert items[2]["id"] == user_item["id"]

    # While still queued, none of them interrupt the running turn.
    assert consume_mid_turn_user_inputs(path) == []

    # Non-owner remote users cannot see internal group messages in the queue.
    remote = TestClient(
        app,
        client=("10.0.0.9", 12345),
        headers={"X-AgentPark-Client-Id": "remote-1", "X-AgentPark-Username": "Remote"},
    )
    assert remote.get(QUEUE_URL, params={"graph_id": "work"}).json()["items"] == []

    # Releasing a group message via send_now delivers it mid-turn just like a user message.
    released = change(client, items[0], "send_now")
    assert released.status_code == 200, released.text
    delivered = consume_mid_turn_user_inputs(path)
    assert len(delivered) == 1
    assert delivered[0]["queue_id"] == items[0]["id"]
    assert delivered[0]["source"] == "group_task_help"
    assert [entry["id"] for entry in read(client)["items"]] == [items[1]["id"], user_item["id"]]
    history = Path(path).with_name("messages.jsonl").read_text(encoding="utf-8")
    assert "[组员中途求助]" in history and "[组员任务结果反馈]" not in history

    # Group messages can also be deleted or edited in the queue without losing meta parts.
    edited = change(client, items[1], "edit", text="修改后的组员反馈")
    assert edited.status_code == 200, edited.text
    edited_item = next(entry for entry in edited.json()["items"] if entry["id"] == items[1]["id"])
    assert edited_item["message"]["parts"][0]["text"] == "修改后的组员反馈"
    assert any(part.get("type") == "meta" and "group_task_feedback" in part.get("meta", {}) for part in edited_item["message"]["parts"])

