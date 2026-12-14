from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.knowledge.contracts import LibraryConfig
from src.knowledge.service import KnowledgeService
from src.web_backend.access_api import AccessApiDomain
from src.node_storage.graph_config_file import write_graph_config
from src.web_backend.knowledge_api import register_knowledge_routes
from src.node_storage.node_config_service import node_config_service
from src.web_backend.node_knowledge_api import register_node_knowledge_routes
from src.node_storage.node_memory_store import clear_node_memory
from tests.test_knowledge_inheritance import make_group
from tests.test_node_knowledge_deposit import deposit


@pytest.fixture
def api(deposit, monkeypatch):
    from src.node_storage import runtime_paths
    service = KnowledgeService(deposit.sources.path.parents[2])
    monkeypatch.setattr(service, 'start', lambda: None)
    monkeypatch.setattr(runtime_paths, '_get_graphs_dir', lambda: str(deposit.directory.parent.parent))
    keys = [service.catalog.create(LibraryConfig(name=name, source_mode='application',
            embedding_url='http://localhost:1111/v1', embedding_model='test', dimensions=8))['id']
            for name in ('A 其他', 'Z 节点', 'Y Graph', 'X Group')]
    node_config_service.write(str(deposit.directory / 'config.json'), {
        'node_id': 'node', 'graph_id': 'graph', 'type_id': 'agent_node', 'knowledge_ids': [keys[1]],
    })
    write_graph_config(str(deposit.directory.parent / 'config.json'), {'knowledge_ids': [keys[2]]})
    make_group(deposit.directory.parent, ['node'], [keys[3]])

    def visible(node_id, graph_id, request):
        if (node_id, graph_id) != ('node', 'graph'):
            raise HTTPException(404, 'not found')

    core = SimpleNamespace(knowledge_service=service, access_api=AccessApiDomain(), node_ops=SimpleNamespace(
        require_node_visible=visible,
        _node_config_for_visibility=lambda graph, node: (graph, node, str(deposit.directory / 'config.json'))))
    app = FastAPI()
    register_knowledge_routes(app, service)
    register_node_knowledge_routes(app, core)
    return TestClient(app, client=('127.0.0.1', 5000)), app, service, keys, deposit


URL = '/api/graphs/graph/nodes/node/knowledge-deposit'


def test_picker_prioritizes_local_and_inherited_libraries_and_original_preview(api):
    client, app, service, keys, deposit = api
    preview = client.get(URL).json()
    assert [item['id'] for item in preview['libraries']] == [keys[3], keys[2], keys[1], keys[0]]
    assert [item['mounted_from'] for item in preview['libraries']] == [['group'], ['graph'], ['node'], []]
    assert preview['can_attach'] is True
    assert 'cats original assistant 0' in client.get(URL + '/turns/user-0').json()['text']
    remote = TestClient(app, client=('192.0.2.1', 5000))
    assert remote.get(URL).status_code == 403
    assert remote.post(URL, json={}).status_code == 403
    assert client.get(URL, params={'library_id': 'missing'}).status_code == 404


def test_save_retry_traceability_and_clear_resets_markers_without_deleting_knowledge(api):
    client, app, service, keys, deposit = api
    preview = client.get(URL, params={'library_id': keys[0]}).json()
    payload = {key: preview[key] for key in ('epoch', 'revision')}
    payload.update(library_id=keys[0], title='决定原文', attach=True)
    response = client.post(URL, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()['saved_messages'] == 6
    assert client.post(URL, json=payload).json()['saved_messages'] == 0
    config = node_config_service.read_strict(str(deposit.directory / 'config.json'))
    assert config['knowledge_ids'] == [keys[1], keys[0]]
    entry_id = response.json()['entry_id']
    path = f'/api/knowledge/{keys[0]}/application-sources/{entry_id}'
    source = client.get(path).json()
    assert source['live_source'] == {'graph_id': 'graph', 'node_id': 'node'}
    assert source['provenance']['records'][0]['id'] == 'user-0'
    assert 'cats original user 0' in source['body']
    assert TestClient(app, client=('192.0.2.1', 5000)).get(path).status_code == 403
    clear_node_memory(str(deposit.directory / 'memory.md'), str(deposit.directory / 'messages.jsonl'))
    assert client.post(URL, json=payload).status_code == 409
    after = client.get(path).json()
    assert after['body'] == source['body']
    assert after['live_source'] is None
    assert client.get(URL, params={'library_id': keys[0]}).json()['marked_messages'] == 0
    assert len(client.get(f'/api/knowledge/{keys[0]}/application-sources').json()['entries']) == 1


def test_inherited_library_does_not_get_copied_into_node_selection(api):
    client, app, service, keys, deposit = api
    preview = client.get(URL, params={'library_id': keys[2]}).json()
    payload = {key: preview[key] for key in ('epoch', 'revision')}
    response = client.post(URL, json={**payload, 'library_id': keys[2], 'title': 'test', 'attach': True})
    assert response.status_code == 200, response.text
    assert node_config_service.read_strict(str(deposit.directory / 'config.json'))['knowledge_ids'] == [keys[1]]


def test_api_creates_application_library_without_folder(api):
    client, *_ = api
    response = client.post('/api/knowledge', json={
        'name': '应用来源', 'source_mode': 'application', 'embedding_url': 'http://localhost:1111/v1',
        'embedding_model': 'test', 'allow_mcp': False,
    })
    assert response.status_code == 200, response.text
    assert response.json()['source_mode'] == 'application'
    assert response.json()['folder'] == ''
