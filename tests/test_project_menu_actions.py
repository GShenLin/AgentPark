import os
from pathlib import Path

import pytest

from src.web_backend import graph_configuration
from tests.test_node_message_queue import queue_app


def test_project_rename_updates_only_the_name_and_survives_a_canvas_save(queue_app):
    client, _, path = queue_app
    url = "/api/graphs/work"
    working_path = str(Path(path).parent)
    assert client.post(url, json={"graph": {"id": "work", "name": "Before", "working_path": working_path}}).is_success
    assert client.patch(url + "/name", json={"name": "  改名后的项目  "}).json() == {"id": "work", "name": "改名后的项目"}
    assert client.patch(url + "/name", json={"name": "  "}).status_code == 422
    assert client.post(url, json={"graph": {"id": "work", "working_path": working_path}}).is_success
    saved = client.get(url).json()["graph"]
    assert (saved["id"], saved["name"], saved["working_path"]) == ("work", "改名后的项目", working_path)
    assert Path(path).is_file()


@pytest.mark.skipif(os.name != "nt", reason="the native folder command targets Windows Explorer")
def test_project_folder_uses_its_linked_path_and_rejects_cross_site_requests(queue_app, monkeypatch):
    client, _, path = queue_app
    url = "/api/graphs/work"
    linked = Path(path).parent
    visited = []
    monkeypatch.setattr(graph_configuration, "open_folder_in_foreground", visited.append)
    local = {"Host": "127.0.0.1"}
    assert client.post(url + "/open-folder", headers=local).is_success
    assert visited.pop() == str(linked.parent)
    assert client.post(url, json={"graph": {"id": "work", "working_path": str(linked)}}).is_success
    assert client.post(url + "/open-folder", headers=local).is_success
    assert visited == [str(linked)]
    assert client.post(url + "/open-folder", headers={**local, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert visited == [str(linked)]
