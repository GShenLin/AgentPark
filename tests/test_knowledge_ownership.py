import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.knowledge.catalog import Catalog
from src.knowledge.contracts import LibraryConfig, LibraryUpdate
from src.knowledge.ownership import ensure_owned, ensure_graph, owned_id, FILENAME, LOCK_FILENAME
from src.knowledge.node_access import effective_knowledge_ids
from src.knowledge.service import KnowledgeService
from src.knowledge.skill import execute
from src.web_backend.knowledge_api import register_knowledge_routes
from src.node_storage.node_memory_store import clear_node_memory
from tests.test_node_knowledge_deposit import append_turn, deposit, command


def test_automatic_scopes_copy_move_and_memory_clear(tmp_path, deposit):
    graph = deposit.directory.parent
    (graph / 'config.json').write_text(json.dumps({'name': 'Team'}), encoding='utf-8')
    (deposit.directory / 'config.json').write_text(json.dumps({'type_id': 'agent_node', 'name': 'Agent'}), encoding='utf-8')
    ensure_graph(tmp_path, graph)
    catalog = Catalog(tmp_path)
    graph_id, node_id = owned_id(graph), owned_id(deposit.directory)
    assert graph_id != node_id
    assert effective_knowledge_ids(tmp_path, [], node_id='node', node_directory=deposit.directory) == (graph_id, node_id)
    saved = deposit.save(command(deposit, node_id), running=False)
    clear_node_memory(str(deposit.directory / 'memory.md'), str(deposit.directory / 'messages.jsonl'))
    assert owned_id(deposit.directory) == node_id
    assert deposit.sources.get(node_id, saved['entry_id'])['body']
    copied = graph / 'copy'
    shutil.copytree(deposit.directory, copied, ignore=shutil.ignore_patterns(FILENAME, LOCK_FILENAME))
    ensure_graph(tmp_path, graph)
    assert owned_id(copied) not in {node_id, graph_id}
    destination = tmp_path / 'another' / 'renamed'
    destination.parent.mkdir()
    shutil.move(str(deposit.directory), destination)
    ensure_graph(tmp_path, destination.parent)
    assert owned_id(destination) == node_id
    assert effective_knowledge_ids(tmp_path, [], node_id='renamed', node_directory=destination) == (owned_id(destination.parent), node_id)
    shutil.rmtree(destination)
    assert catalog.get(node_id).name
    assert deposit.sources.get(node_id, saved['entry_id'])['body']
    assert not catalog.directory(node_id).exists()


def test_concurrent_allocation_is_idempotent(tmp_path):
    catalog = Catalog(tmp_path)
    with ThreadPoolExecutor(max_workers=6) as pool:
        keys = list(pool.map(lambda _: ensure_owned(catalog, tmp_path / 'node', 'Agent'), range(12)))
    assert len(set(keys)) == 1
    assert len(catalog.list()) == 1
    assert not catalog.directory(keys[0]).exists()


def test_empty_libraries_read_and_supervisor_never_build_index(tmp_path):
    service = KnowledgeService(tmp_path)
    key = ensure_owned(service.catalog, tmp_path / 'node', 'Agent')
    app = FastAPI()
    register_knowledge_routes(app, service)
    client = TestClient(app, client=('127.0.0.1', 1234))
    try:
        service.start()
        assert service._initialized.wait(5)
        assert client.get('/api/knowledge').json()['libraries'][0]['progress']['status'] == 'empty'
        assert client.get(f'/api/knowledge/{key}/documents').json()['items'] == []
        assert client.post(f'/api/knowledge/{key}/search', json={'query': 'hello'}).json()['matches'] == []
        assert not service.catalog.directory(key).exists()
        config = LibraryUpdate(name='Agent', source_mode='application', embedding_url='http://localhost:1', embedding_model='test')
        service.update(key, config)
        time.sleep(1.1)
        assert service.list()['libraries'][0]['progress']['status'] == 'empty'
        assert not service.catalog.directory(key).exists()
        assert service.error == ''
    finally:
        service.close()


def test_keyword_worker_indexes_existing_and_new_snapshots_without_model(tmp_path, deposit):
    service = KnowledgeService(tmp_path)
    key = ensure_owned(service.catalog, deposit.directory, 'Agent')
    saved = deposit.save(command(deposit, key), running=False)
    assert service.application_sources.pending(key)
    store = service.store(key)
    assert not store.path.exists()
    app = FastAPI()
    register_knowledge_routes(app, service)
    client = TestClient(app, client=('127.0.0.1', 1234))
    url = f'/api/knowledge/{key}/search'

    def wait_for_ready(count):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            status = store.status()
            assert status['status'] not in {'failed', 'completed_with_errors'}, status
            assert not service.error, service.error
            if status['status'] == 'completed' and status['documents'].get('ready') == count:
                return
            time.sleep(0.05)
        pytest.fail(f'Expected {count} searchable documents: {store.status()}')

    try:
        service.start()
        assert service._initialized.wait(5)
        wait_for_ready(1)
        response = client.post(url, json={'query': 'cats'})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['mode'] == 'keyword'
        assert result['partial'] is False
        hit = result['matches'][0]
        assert hit['channels'] == ['keyword']
        assert hit['source_id'] == saved['entry_id']
        assert client.get(f'/api/knowledge/{key}/chunks/{hit["chunk_id"]}').json()['text'] == hit['text']
        assert execute(tmp_path, {'action': 'search', 'library_id': key, 'query': 'cats'},
                       library_ids=(key,))['matches'][0]['source_id'] == saved['entry_id']
        for mode in ('hybrid', 'semantic'):
            error = client.post(url, json={'query': 'cats', 'mode': mode})
            assert error.status_code == 400
            assert 'Embedding' in error.json()['detail']
        append_turn(deposit.directory, 3)
        second = deposit.save(command(deposit, key), running=False)
        wait_for_ready(2)
        result = client.post(url, json={'query': 'cats', 'mode': 'keyword'}).json()
        assert {match['source_id'] for match in result['matches']} == {saved['entry_id'], second['entry_id']}
        assert not service.application_sources.pending(key)
        assert service.status(key)['chunks'].get('1', 0) == 0
        assert not (store.directory / 'vectors').exists()
        assert not (store.directory / 'vectors.sqlite3').exists()
    finally:
        service.close()

    # Switching to a default model uses a fresh generation and preserves keyword data and original snapshots.
    template = service.catalog.create(LibraryConfig(name='Template', source_mode='application',
                                      embedding_url='http://localhost:1', embedding_model='test'))['id']
    assert client.post(f'/api/knowledge/{template}/default-index').status_code == 200
    assert service.catalog.get(key).embedding_model == 'test'
    assert service.catalog.directory(key) != store.directory
    assert store.status()['documents']['ready'] == 2
    assert service.application_sources.has_sources(key)
    later = ensure_owned(service.catalog, tmp_path / 'later', 'Later')
    assert service.catalog.get(later).embedding_model == 'test'
    assert service.catalog.get(later).allow_mcp is False
    assert not service.catalog.directory(later).exists()
    assert service.catalog.get(template).allow_mcp is True


def test_partial_embedding_configuration_is_rejected():
    for fields in [{'embedding_url': 'http://localhost:1'}, {'embedding_model': 'model'}]:
        with pytest.raises(ValueError):
            LibraryConfig(name='invalid', source_mode='application', **fields)
    with pytest.raises(ValueError, match='目录知识库必须配置向量模型'):
        LibraryConfig(name='directory', folder='notes')


def test_owner_repair_does_not_guess_configuration_for_existing_index(tmp_path):
    catalog = Catalog(tmp_path)
    node = tmp_path / 'node'
    key = ensure_owned(catalog, node, 'Agent')
    catalog.directory(key).mkdir(parents=True)
    with catalog.connect() as db:
        db.execute('DELETE FROM libraries WHERE id=?', (key,))
    with pytest.raises(ValueError, match='配置缺失'):
        ensure_owned(catalog, node, 'Agent')
    assert owned_id(node) == key


def test_api_node_clone_and_graph_copy_get_independent_libraries(tmp_path, monkeypatch):
    import src.web_backend as backend
    from src.runtime_events import event_config_store
    monkeypatch.setattr(event_config_store, 'event_config_path', lambda: str(tmp_path / 'events.json'))
    from src.node_storage.runtime_paths import _get_graphs_dir
    client = TestClient(backend.create_app(), client=('127.0.0.1', 1234))
    assert client.post('/api/graphs/team', json={'graph': {'name': 'Team'}}).status_code == 200
    assert client.post('/api/nodes/instances', json={'graph_id': 'team', 'node_id': 'one', 'type_id': 'append_node'}).status_code == 200
    graph = Path(_get_graphs_dir()) / 'team'
    original = owned_id(graph / 'one')
    response = client.post('/api/nodes/instances/one/clone?graph_id=team', json={'new_node_id': 'two'})
    assert response.status_code == 200, response.text
    assert owned_id(graph / 'two') != original
    response = client.post('/api/graphs/copy', json={'source_graph_id': 'team', 'graph': {'name': 'Copy'}})
    assert response.status_code == 200, response.text
    copied = graph.parent / 'copy'
    assert owned_id(copied) != owned_id(graph)
    assert owned_id(copied / 'one') != original
