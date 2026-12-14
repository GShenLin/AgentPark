import json

from fastapi.testclient import TestClient
import pytest

from src.web_backend import create_app


@pytest.fixture
def setup(tmp_path):
    graph = tmp_path / "memories" / "default"
    for name, kind in (("agent", "agent_node"), ("other", "agent_node"), ("clock", "clock_node")):
        directory = graph / name
        directory.mkdir(parents=True)
        (directory / "config.json").write_text(json.dumps({"node_id": name, "type_id": kind}), encoding="utf-8")
    app = create_app()
    client = TestClient(app, client=("127.0.0.1", 12345))
    try:
        yield client, app, graph
    finally:
        client.close()


def settings(**updates):
    return {"name": "daily check", "prompt": "请描述图片", "schedule": {"kind": "every", "seconds": 60, "repeat": False}, **updates}


SCHEDULES = "/api/nodes/instances/agent/schedules"


def test_owner_manages_tasks_and_uploaded_attachments(setup):
    client, _, graph = setup
    assert client.get(SCHEDULES).json() == {"jobs": [], "recent_runs": []}
    assert not (graph / "cron.sqlite3").exists()
    upload = client.post("/api/files/upload", files=[("files", ("example.png", b"test image", "image/png"))])
    assert upload.status_code == 200, upload.text
    attachment = {key: upload.json()["files"][0][key] for key in ("name", "path", "mime", "kind")}
    response = client.post(SCHEDULES, json=settings(attachments=[attachment]))
    assert response.status_code == 200, response.text
    job = response.json()
    assert job["access_role"] == "developer"
    assert job["schedule"]["repeat"] is False
    assert job["attachments"] == [attachment]
    assert client.get(SCHEDULES).json()["jobs"] == [job]

    update = {"job_id": job["id"], "expected_revision": job["revision"], "enabled": False, "attachments": []}
    assert client.patch(SCHEDULES.replace("agent", "other"), json=update).status_code == 404
    response = client.patch(SCHEDULES, json=update)
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["attachments"] == [] and not updated["enabled"]
    assert client.patch(SCHEDULES, json=update).status_code == 409
    assert client.delete(f"{SCHEDULES}/{job['id']}?expected_revision={updated['revision']}").status_code == 200
    assert client.get(SCHEDULES).json()["jobs"] == []


def test_validation_rejects_non_upload_paths_and_invalid_targets(setup):
    client, _, graph = setup
    example = {"path": str(graph / "agent" / "config.json"), "name": "config.json", "kind": "file", "mime": ""}
    assert client.post(SCHEDULES, json=settings(attachments=[example])).status_code == 422
    assert client.post(SCHEDULES, json=settings(attachments=[{**example, "path": "https://example.invalid/file"}])).status_code == 422
    assert client.post(SCHEDULES, json=settings(schedule={"kind": "at", "at": "2000-01-01T00:00:00Z"})).status_code == 422
    assert client.post(SCHEDULES, json=settings(access_role="developer")).status_code == 422
    assert client.get(SCHEDULES.replace("agent", "clock")).status_code == 422
    assert not (graph / "agent" / "sessions").exists()


def test_tasks_on_same_node_own_their_folders(setup, tmp_path):
    client, _, graph = setup
    node_folder, first_folder, second_folder = (tmp_path / name for name in ("node", "first", "second"))
    for folder in (node_folder, first_folder, second_folder):
        folder.mkdir()
    config_path = graph / "agent" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) | {"working_path": str(node_folder)}
    config_path.write_text(json.dumps(config), encoding="utf-8")

    def create(name, folder):
        return client.post(SCHEDULES, json=settings(name=name, workspace={"path": str(folder)})).raise_for_status().json()

    first = create("first", first_folder)
    second = create("second", second_folder)
    new_folder = {"path": str(node_folder), "worker_id": ""}
    body = {"job_id": first["id"], "expected_revision": first["revision"], "workspace": new_folder}
    updated = client.patch(SCHEDULES, json=body).raise_for_status().json()
    assert first["workspace"]["path"] == str(first_folder)
    assert updated["workspace"] == new_folder
    assert second["workspace"]["path"] == str(second_folder)
    assert client.get(SCHEDULES).json()["jobs"] == [updated, second]
    assert json.loads(config_path.read_text(encoding="utf-8")) == config
    for path in ("relative", str(tmp_path / "missing")):
        assert client.post(SCHEDULES, json=settings(workspace={"path": path})).status_code == 422
    assert client.post(SCHEDULES, json=settings(workspace={"path": str(first_folder), "worker_id": "old-worker"})).status_code == 422


def test_nonowners_cannot_read_or_configure_node_schedules(setup):
    owner, app, _ = setup
    job = owner.post(SCHEDULES, json=settings()).json()
    remote = TestClient(app, client=("192.0.2.42", 12345))
    try:
        assert remote.get(SCHEDULES).status_code == 403
        assert remote.post(SCHEDULES, json=settings()).status_code == 403
        assert remote.patch(SCHEDULES, json={"job_id": job["id"], "expected_revision": 1, "enabled": False}).status_code == 403
        assert remote.delete(f"{SCHEDULES}/{job['id']}?expected_revision=1").status_code == 403
    finally:
        remote.close()
    assert owner.post(SCHEDULES.replace("/schedules", "/pending"),
                      json={"payload": "imposter", "source": "cron"}).status_code == 422
