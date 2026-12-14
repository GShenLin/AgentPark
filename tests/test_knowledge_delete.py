import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.knowledge.contracts import LibraryConfig, LibraryUpdate
from src.knowledge.imported_sources import blob_path, fingerprint
from src.knowledge.merge import LibraryMerge, MergeRequest
from src.knowledge.node_access import effective_knowledge_ids, selected_libraries
from src.knowledge.ownership import ensure_graph, owned_id, set_default
from src.node_storage.graph_config_file import write_graph_config
from tests.test_knowledge_api import setup
from tests.test_knowledge_inheritance import make_group
from tests.test_node_knowledge_deposit import command, deposit


def owner(app):
    return TestClient(app, client=('127.0.0.1', 5000))


def test_delete_cleans_all_generations_and_only_target_sources(setup, deposit):
    service, app, config = setup
    catalog = service.catalog
    note = Path(config.folder) / 'note.md'
    note.write_text('original notes', encoding='utf-8')
    source = catalog.create(config)['id']
    target, other = [catalog.create(LibraryConfig(name=name, source_mode='application'))['id']
                     for name in ('target', 'other')]
    saved = deposit.save(command(deposit, target), running=False)
    receipt_epoch = service.application_sources.get(target, saved['entry_id'])['epoch']
    assert service.application_sources.receipts(receipt_epoch, target)
    merge = LibraryMerge(catalog)
    for key in (target, other):
        request = MergeRequest(source_ids=[source], target_id=key)
        merge.commit(request.model_copy(update={'revision': merge.preview(request)['revision']}))
    blob = blob_path(catalog.workspace, fingerprint(note), note.suffix)
    assert blob.is_file()
    original_chat = (deposit.directory / 'messages.jsonl').read_bytes()
    old_index = service.store(target, initialize=True).path
    set_default(catalog, source)
    new_index = service.store(target, initialize=True).path
    assert old_index != new_index and old_index.exists() and new_index.exists()

    url = f'/api/knowledge/{target}'
    remote = TestClient(app, client=('192.0.2.1', 5000))
    assert remote.delete(url).status_code == 403
    assert old_index.exists()
    with owner(app) as client:
        assert client.delete(url).json() == {'ok': True}
        assert client.delete(url).status_code == 404
        assert client.get(f'{url}/documents').status_code == 404
        assert client.post(f'{url}/search', json={'query': 'notes'}).status_code == 404
        assert {row['id'] for row in client.get('/api/knowledge').json()['libraries']} == {source, other}
        assert {row['value'] for row in client.get('/api/knowledge/options').json()['options']} == {source, other}
        assert not catalog.index_root(target).exists()
        assert service.application_sources.list(target) == []
        assert service.application_sources.receipts(receipt_epoch, target) == {}
        assert not service.application_sources.has_sources(target)
        assert service.application_sources.has_sources(other)
        assert blob.is_file()
        assert client.delete(f'/api/knowledge/{other}').status_code == 200
        assert not blob.exists()
        assert client.delete(f'/api/knowledge/{source}').status_code == 200

    with closing(catalog.connect()) as db:
        assert db.execute('SELECT * FROM index_configs').fetchall() == []
    assert note.read_text(encoding='utf-8') == 'original notes'
    assert (deposit.directory / 'messages.jsonl').read_bytes() == original_chat
    with pytest.raises(KeyError, match='已删除'):
        deposit.save(command(deposit, target), running=False)


@pytest.mark.parametrize('status', ['queued', 'running', 'stopping'])
def test_delete_rejects_active_jobs_and_allows_paused_jobs(setup, status):
    service, app, config = setup
    key = service.catalog.create(config)['id']
    store = service.store(key, initialize=True)
    with store.connect() as db:
        db.execute('UPDATE job SET status=?', (status,))
    with owner(app) as client:
        path = f'/api/knowledge/{key}'
        assert client.delete(path).status_code == 409
        assert store.path.exists()
        assert not service.catalog.is_deleted(key)
        with store.connect() as db:
            db.execute("UPDATE job SET status='paused'")
        assert client.delete(path).status_code == 200


def test_owned_deletion_survives_provisioning_and_revokes_all_scopes(setup):
    service, app, config = setup
    catalog = service.catalog
    graph = catalog.workspace / 'graphs' / 'team'
    node = graph / 'agent'
    node.mkdir(parents=True)
    (node / 'config.json').write_text(json.dumps({'type_id': 'agent_node'}), encoding='utf-8')
    shared = catalog.create(config)['id']
    write_graph_config(str(graph / 'config.json'), {'knowledge_ids': [shared]})
    ensure_graph(catalog.workspace, graph)
    graph_key, node_key = owned_id(graph), owned_id(node)
    make_group(graph, ['agent'], [shared])

    def selected():
        ids = effective_knowledge_ids(catalog.workspace, [shared], node_id='agent', node_directory=node)
        return [row['id'] for row in selected_libraries(catalog.workspace, ids)]

    assert selected() == [graph_key, shared, node_key]
    with owner(app) as client:
        for key in (shared, node_key, graph_key):
            assert client.delete(f'/api/knowledge/{key}').status_code == 200
    ensure_graph(catalog.workspace, graph)
    assert catalog.list() == []
    assert selected() == []
    assert (node / 'config.json').is_file()


def test_delete_keeps_nested_source_directory_safe(setup):
    service, app, config = setup
    key = service.catalog.create(config)['id']
    folder = service.catalog.index_root(key) / 'notes'
    folder.mkdir(parents=True)
    note = folder / 'note.md'
    note.write_text('keep me', encoding='utf-8')
    service.update(key, LibraryUpdate(**{**config.model_dump(), 'folder': str(folder)}))
    with owner(app) as client:
        assert client.delete(f'/api/knowledge/{key}').status_code == 409
    assert note.is_file()
    assert not service.catalog.is_deleted(key)


def test_delete_can_retry_after_filesystem_failure(setup, monkeypatch):
    service, app, config = setup
    key = service.catalog.create(config)['id']
    service.store(key, initialize=True)
    root = service.catalog.index_root(key)
    with owner(app) as client:
        url = f'/api/knowledge/{key}'
        with monkeypatch.context() as patch:
            def locked(path):
                assert path == root
                raise PermissionError('file is in use')
            patch.setattr(shutil, 'rmtree', locked)
            response = client.delete(url)
        assert response.status_code == 409
        assert '重试' in response.json()['detail']
        assert root.exists()
        assert client.get('/api/knowledge/options').json()['options'] == []
        assert client.get('/api/knowledge').json()['libraries'][0]['progress']['status'] == 'deleting'
        assert client.delete(url).status_code == 200
        assert not root.exists()


def test_delete_waits_for_inflight_index_read(setup, monkeypatch):
    from src.knowledge.database import Database

    service, app, config = setup
    key = service.catalog.create(config)['id']
    index = service.store(key, initialize=True).path
    reading, deleting, release = [threading.Event() for _ in range(3)]
    read_documents = Database.documents
    delete = service.delete

    def read(store, *args):
        reading.set()
        assert release.wait(5)
        assert index.exists()
        return read_documents(store, *args)

    def remove(identity):
        deleting.set()
        return delete(identity)

    monkeypatch.setattr(Database, 'documents', read)
    monkeypatch.setattr(service, 'delete', remove)
    url = f'/api/knowledge/{key}'
    with owner(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        read_request = pool.submit(client.get, f'{url}/documents')
        try:
            assert reading.wait(5)
            delete_request = pool.submit(client.delete, url)
            assert deleting.wait(5)
        finally:
            release.set()
        assert read_request.result().status_code == 200
        assert delete_request.result().status_code == 200
    assert not index.exists()
