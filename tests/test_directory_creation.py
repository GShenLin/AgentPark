import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.workspace_directories import CreateDirectoryRequest, create_directory
from src.web_backend.directory_api import create_folder
from src.web_backend.remote_workspace_api import RemoteWorkspaceApiDomain, WorkerDirectoryCreateRequest
from src.remote_worker.protocol import RemoteTask
from src.remote_workspace.operations import WorkspaceOperationRegistry


def test_create_one_child_and_never_replace_existing_entries(tmp_path):
    request = CreateDirectoryRequest(parent_path=str(tmp_path), name="项目 资料")
    created = create_directory(request)
    assert created.path == str(tmp_path / "项目 资料")
    assert (tmp_path / "项目 资料").is_dir()
    with pytest.raises(FileExistsError):
        create_directory(request)
    (tmp_path / "file").write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        create_directory(CreateDirectoryRequest(parent_path=str(tmp_path), name="file"))
    assert (tmp_path / "file").read_text() == "keep"


@pytest.mark.parametrize("name", ["", " ", ".", "..", "../outside", "a/b", "a\\b", "C:\\temp", "/tmp", "a\x00b", "CON", "nul.txt", "COM1", "trailing.", "trailing "])
def test_reject_non_child_names(tmp_path, name):
    before = set(tmp_path.iterdir())
    with pytest.raises(ValidationError):
        CreateDirectoryRequest(parent_path=str(tmp_path), name=name)
    assert set(tmp_path.iterdir()) == before


def test_missing_and_relative_parents_do_not_get_created(tmp_path):
    before = set(tmp_path.iterdir())
    with pytest.raises(NotADirectoryError):
        create_directory(CreateDirectoryRequest(parent_path=str(tmp_path / "missing"), name="child"))
    with pytest.raises(ValueError, match="绝对"):
        create_directory(CreateDirectoryRequest(parent_path="relative", name="child"))
    assert set(tmp_path.iterdir()) == before


def test_http_contract_errors_and_permission_reporting(tmp_path, monkeypatch):
    app = FastAPI()
    app.post('/api/files/directories')(create_folder)
    client = TestClient(app)
    payload = {"parent_path": str(tmp_path), "name": "child"}
    response = client.post('/api/files/directories', json=payload)
    assert response.status_code == 200
    assert response.json()["path"] == str(tmp_path / "child")
    assert client.post('/api/files/directories', json=payload).status_code == 409
    assert client.post('/api/files/directories', json={**payload, "name": "../escape"}).status_code == 422
    assert client.post('/api/files/directories', json={**payload, "name": 123}).status_code == 422
    assert client.post('/api/files/directories', json={**payload, "unexpected": True}).status_code == 422
    assert client.post('/api/files/directories', json={**payload, "parent_path": str(tmp_path / "missing")}).status_code == 404
    def deny(_):
        raise PermissionError("denied")
    monkeypatch.setattr('src.web_backend.directory_api.create_directory', deny)
    assert client.post('/api/files/directories', json=payload).status_code == 403


@pytest.mark.parametrize("worker_id", ["selected-remote", "peer:selected-remote"])
def test_remote_creation_dispatches_to_selected_device(tmp_path, monkeypatch, worker_id):
    api = RemoteWorkspaceApiDomain()
    registry = WorkspaceOperationRegistry()
    worker = {"workspace_path": str(tmp_path), "capabilities": list(registry.capabilities)}
    def wait(identity, timeout):
        assert identity == worker_id
        return worker
    def execute(payload):
        assert payload['worker_id'] == worker_id
        assert payload['tool_name'] == 'create_directory'
        return registry.execute(RemoteTask(
            task_id=payload['task_id'], tool_name=payload['tool_name'],
            arguments=payload['arguments'], working_path=payload['working_path'], timeout_seconds=15,
        ))
    monkeypatch.setattr(api, '_wait_online', wait)
    monkeypatch.setattr(api, '_execute', execute)
    request = WorkerDirectoryCreateRequest(worker_id=worker_id, parent_path=str(tmp_path), name="remote folder")
    assert api.create_worker_directory(request)['path'] == str(tmp_path / 'remote folder')
    assert (tmp_path / 'remote folder').is_dir()
    worker['capabilities'] = ['list_directories']
    with pytest.raises(HTTPException, match="更新"):
        api.create_worker_directory(request)
    api.close()
