"""Conversation previews must resolve exactly the owning node's workspace."""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.web_backend.core_system_api import SystemApiDomain


def preview_api(config, *, host='127.0.0.1', base_url='http://127.0.0.1:8788'):
    calls = []

    def get_config(node_id, graph, request=None):
        calls.append((node_id, graph, request))
        return {"node": config}

    api = SystemApiDomain(SimpleNamespace(node_ops=SimpleNamespace(get_node_instance_config=get_config)))
    app = FastAPI()
    app.get('/api/files/read')(api.read_file)
    app.get('/api/files/preview')(api.preview_file)
    app.get('/api/files/raw')(api.raw_file)
    app.post('/api/files/open-containing-folder')(api.open_containing_folder)
    return TestClient(app, base_url=base_url, client=(host, 50000)), calls


def test_preview_uses_node_workspace_for_encoded_chinese_path(tmp_path):
    workspace = tmp_path / 'project with spaces'
    target = workspace / 'Docs' / 'Configuration_配置说明' / '峭壁Spline移动触发器配置说明.md'
    target.parent.mkdir(parents=True)
    target.write_text('# 峭壁 Spline\n配置正文', encoding='utf-8')
    client, calls = preview_api({'working_path': str(workspace)})

    response = client.get('/api/files/read', params={
        'path': target.relative_to(workspace).as_posix(), 'node_id': 'Hermes Agent1', 'graph_id': 'DemoGame',
    })

    assert response.status_code == 200
    assert response.json() == {'path': str(target), 'content': '# 峭壁 Spline\n配置正文'}
    assert calls[0][:2] == ('Hermes Agent1', 'DemoGame')
    assert calls[0][2] is not None


def test_preview_inherits_graph_workspace(tmp_path, monkeypatch):
    import src.runtime_context.agent_environment_context as environment
    monkeypatch.setattr(environment, '_read_graph_working_path', lambda graph: str(tmp_path) if graph == 'DemoGame' else '')
    target = tmp_path / '说明.md'
    target.write_text('inherited', encoding='utf-8')
    client, _ = preview_api({'working_path': ''})
    response = client.get('/api/files/read', params={'path': '说明.md', 'node_id': 'worker', 'graph_id': 'DemoGame'})
    assert response.status_code == 200
    assert response.json()['path'] == str(target)


def test_missing_preview_reports_resolved_path_without_searching_other_roots(tmp_path):
    client, _ = preview_api({'working_path': str(tmp_path)})
    response = client.get('/api/files/read', params={'path': 'missing.md', 'node_id': 'worker', 'graph_id': 'DemoGame'})
    assert response.status_code == 404
    assert str(tmp_path / 'missing.md') in response.json()['detail']


def test_preview_checks_node_visibility_even_for_absolute_paths(tmp_path):
    def denied(*args, **kwargs):
        raise HTTPException(status_code=403, detail='node is private')
    api = SystemApiDomain(SimpleNamespace(node_ops=SimpleNamespace(get_node_instance_config=denied)))
    with pytest.raises(HTTPException) as error:
        api.read_file(str(tmp_path / 'secret.md'), node_id='worker', graph_id='DemoGame')
    assert error.value.status_code == 403


@pytest.mark.parametrize('path', ['relative.md', 'D:/remote/file.md'])
def test_preview_does_not_read_remote_node_paths_on_server(path):
    client, _ = preview_api({'working_path': 'D:/remote', 'remote_enabled': True})
    response = client.get('/api/files/read', params={'path': path, 'node_id': 'worker', 'graph_id': 'DemoGame'})
    assert response.status_code == 400
    assert 'Remote node' in response.json()['detail']


@pytest.mark.parametrize('query', [{'node_id': 'worker'}, {'graph_id': 'DemoGame'}])
def test_preview_rejects_incomplete_context(query):
    client, _ = preview_api({})
    assert client.get('/api/files/read', params={'path': 'x.md', **query}).status_code == 400


@pytest.mark.parametrize('filename,kind,payload', [
    ('说明.md', 'text', '# 配置说明'.encode('utf-8')),
    ('image.png', 'image', b'\x89PNG\x00\xff'),
    ('audio.mp3', 'audio', b'ID3\x00\xff'),
    ('video.mp4', 'video', b'\x00ftyp\xff'),
    ('document.pdf', 'pdf', b'%PDF-1.7\x00\xff'),
    ('archive.zip', 'download', b'PK\x00\xff'),
])
def test_all_preview_and_download_formats_share_the_node_workspace(tmp_path, filename, kind, payload):
    target = tmp_path / filename
    target.write_bytes(payload)
    client, _ = preview_api({'working_path': str(tmp_path)})
    query = {'path': filename, 'node_id': 'Hermes Agent1', 'graph_id': 'DemoGame'}
    preview = client.get('/api/files/preview', params=query)
    assert preview.status_code == 200
    result = preview.json()
    assert result['path'] == str(target) and result['kind'] == kind
    if kind == 'text':
        assert result['content'] == '# 配置说明'
    else:
        assert 'content' not in result
    for download in (False, True):
        raw = client.get('/api/files/raw', params={**query, 'download': download})
        assert raw.status_code == 200 and raw.content == payload
        if download:
            assert raw.headers['content-disposition'].startswith('attachment;')


@pytest.mark.parametrize('endpoint', ['preview', 'raw'])
def test_media_previews_never_read_remote_node_paths_on_the_server(endpoint):
    client, _ = preview_api({'working_path': 'D:/remote', 'remote_enabled': True})
    response = client.get('/api/files/' + endpoint, params={'path': 'image.png', 'node_id': 'worker', 'graph_id': 'DemoGame'})
    assert response.status_code == 400 and 'Remote node' in response.json()['detail']


def test_open_containing_folder_uses_the_preview_workspace_and_native_folder_verb(tmp_path, monkeypatch):
    folder = tmp_path / '测试 关卡说明,第 1 章'
    folder.mkdir()
    (folder / '附录 A.md').write_text('text', encoding='utf-8')
    launch = Mock()
    monkeypatch.setattr(os, 'startfile', launch, raising=False)
    client, calls = preview_api({'working_path': str(tmp_path)})
    target = {'path': '测试 关卡说明,第 1 章/附录 A.md', 'node_id': 'Hermes Agent1', 'graph_id': 'DemoGame'}
    assert client.get('/api/files/preview', params=target).json()['can_open_containing_folder'] is True
    launch.assert_not_called()

    response = client.post('/api/files/open-containing-folder', json=target, headers={'Origin': 'http://127.0.0.1:8788'})
    assert response.status_code == 200 and response.json() == {'ok': True}
    assert calls[-1][:2] == ('Hermes Agent1', 'DemoGame')
    assert calls[-1][2] is not None
    launch.assert_called_once_with(str(folder), 'explore')


@pytest.mark.parametrize('client_options, headers', [
    ({'host': '192.0.2.5'}, {}),
    ({'base_url': 'http://example.test'}, {}),
    ({}, {'Origin': 'https://example.test'}),
    ({}, {'Sec-Fetch-Site': 'cross-site'}),
])
def test_native_folder_action_is_not_available_to_remote_or_cross_site_clients(tmp_path, monkeypatch, client_options, headers):
    target = tmp_path / 'doc.md'
    target.write_text('text', encoding='utf-8')
    launch = Mock()
    monkeypatch.setattr(os, 'startfile', launch, raising=False)
    client, _ = preview_api({}, **client_options)
    response = client.get('/api/files/preview', params={'path': str(target)}, headers=headers)
    assert response.status_code == 200 and response.json()['can_open_containing_folder'] is False
    assert client.post('/api/files/open-containing-folder', json={'path': str(target)}, headers=headers).status_code == 403
    launch.assert_not_called()


def test_native_folder_action_is_not_available_without_windows_shell(tmp_path, monkeypatch):
    target = tmp_path / 'doc.md'
    target.write_text('text', encoding='utf-8')
    monkeypatch.delattr(os, 'startfile', raising=False)
    client, _ = preview_api({})
    assert client.get('/api/files/preview', params={'path': str(target)}).json()['can_open_containing_folder'] is False
    assert client.post('/api/files/open-containing-folder', json={'path': str(target)}).status_code == 501


def test_open_containing_folder_rejects_missing_files_and_remote_node_paths(tmp_path, monkeypatch):
    launch = Mock()
    monkeypatch.setattr(os, 'startfile', launch, raising=False)
    client, _ = preview_api({'working_path': str(tmp_path)})
    route = '/api/files/open-containing-folder'
    assert client.post(route, json={'path': str(tmp_path / 'missing.md')}).status_code == 404
    assert client.post(route, json={'path': str(tmp_path)}).status_code == 404
    remote, _ = preview_api({'remote_enabled': True})
    assert remote.post(route, json={'path': 'doc.md', 'graph_id': 'DemoGame', 'node_id': 'worker'}).status_code == 400
    launch.assert_not_called()


def test_open_containing_folder_reports_shell_errors(tmp_path, monkeypatch):
    target = tmp_path / 'doc.md'
    target.write_text('text', encoding='utf-8')
    monkeypatch.setattr(os, 'startfile', Mock(side_effect=OSError('shell unavailable')), raising=False)
    client, _ = preview_api({})
    response = client.post('/api/files/open-containing-folder', json={'path': str(target)})
    assert response.status_code == 500 and 'shell unavailable' in response.json()['detail']


def test_memory_urls_use_configured_memory_storage_and_keep_visibility_checks(tmp_path, monkeypatch):
    root = tmp_path / 'external memories'
    target = root / 'DemoGame' / 'Worker' / '说明.md'
    target.parent.mkdir(parents=True)
    (target.parent / 'config.json').write_text('{}', encoding='utf-8')
    target.write_text('memory document', encoding='utf-8')
    monkeypatch.setattr('src.web_backend.system_file_read_api._get_graphs_dir', lambda: str(root))
    checks = []
    core = SimpleNamespace(
        graph_api=SimpleNamespace(require_graph_visible=lambda graph, request: checks.append(graph)),
        node_ops=SimpleNamespace(require_node_visible=lambda node, graph, request: checks.append((graph, node))),
    )
    api = SystemApiDomain(core)
    assert api.preview_file('/memories/DemoGame/Worker/说明.md')['content'] == 'memory document'
    assert checks == ['DemoGame', ('DemoGame', 'Worker')]
    with pytest.raises(HTTPException) as denied:
        api.preview_file('/memories/../outside.md')
    assert denied.value.status_code == 400
    with pytest.raises(HTTPException) as denied:
        api.preview_file('/memories/DemoGame/groups.sqlite3')
    assert denied.value.status_code == 404

    launch = Mock()
    monkeypatch.setattr(os, 'startfile', launch, raising=False)
    app = FastAPI()
    app.post('/api/files/open-containing-folder')(api.open_containing_folder)
    client = TestClient(app, base_url='http://127.0.0.1:8788', client=('127.0.0.1', 50000))
    checks.clear()
    response = client.post('/api/files/open-containing-folder', json={'path': '/memories/DemoGame/Worker/说明.md'})
    assert response.status_code == 200
    assert checks == ['DemoGame', ('DemoGame', 'Worker')]
    launch.assert_called_once_with(str(target.parent), 'explore')
