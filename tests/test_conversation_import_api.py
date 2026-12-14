import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.web_backend.conversation_import_api import register_conversation_import_routes
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_memory_store import clear_node_memory
from tests.test_conversation_import import conversation


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr('src.web_backend.conversation_import_api.connection_status',
                        lambda: {'available': False, 'reason': 'chatgpt_connection_required'})
    monkeypatch.setattr('src.web_backend.conversation_import_api.doubaowork_status',
                        lambda: {'available': True})
    for name in ('source', 'target', 'other'):
        folder = tmp_path / 'graph' / name
        node_config_service.write(str(folder / 'config.json'), {
            'node_id': name, 'graph_id': 'graph', 'type_id': 'agent_node', 'state': 'idle'})

    def visible(node, graph, request):
        if graph != 'graph' or node not in {'source', 'target', 'other'}:
            raise HTTPException(404, 'not found')

    core = SimpleNamespace(node_ops=SimpleNamespace(require_node_visible=visible,
        _node_config_for_visibility=lambda graph, node: (graph, node, str(tmp_path / graph / node / 'config.json'))))
    app = FastAPI()
    register_conversation_import_routes(app, core)
    return TestClient(app, client=('127.0.0.1', 5000)), app, tmp_path


URL = '/api/graphs/graph/nodes/target/conversation-imports'


def test_doubaowork_source_preview_commit_and_original(api, monkeypatch):
    from src.conversation_import.doubaowork import DoubaoWorkSource, parse_snapshot
    from tests.test_doubaowork_import import raw
    client, app, root = api
    original = raw()
    monkeypatch.setattr(DoubaoWorkSource, 'list_conversations', lambda self: [
        {'id': '123', 'title': '测试', 'available': True, 'reason': ''}])
    monkeypatch.setattr(DoubaoWorkSource, 'read', lambda self, identity: parse_snapshot(original))
    assert next(s for s in client.get('/api/conversation-sources').json()['sources']
                if s['id'] == 'doubaowork')['available'] is True
    assert client.get('/api/conversation-sources/doubaowork/conversations').status_code == 200
    prepared = client.post(URL + '/preview', json={'source': 'doubaowork', 'ids': ['123']})
    assert prepared.status_code == 200, prepared.text
    committed = client.post(URL, json={'preview_id': prepared.json()['preview_id']})
    assert committed.status_code == 200, committed.text
    source_id = committed.json()['saved'][0]
    parts, offset = [], 0
    while True:
        result = client.get(URL + '/' + source_id, params={'offset': offset}).json()
        parts.append(result['content'])
        offset = result['next_offset']
        if offset is None:
            break
    assert json.loads(''.join(parts)) == original


def test_owner_boundary_preview_commit_retry_and_original(api):
    client, app, root = api
    command = {'source': 'chatgpt_file', 'conversations': [conversation()]}
    remote = TestClient(app, client=('192.0.2.1', 5000))
    assert remote.get('/api/conversation-sources').status_code == 403
    assert remote.post(URL + '/preview', json=command).status_code == 403
    prepared = client.post(URL + '/preview', json=command)
    assert prepared.status_code == 200, prepared.text
    preview = prepared.json()
    assert preview['conversations'][0]['message_count'] == 3
    assert client.get(URL).json()['conversations'] == []
    body = {'preview_id': preview['preview_id']}
    assert client.post(URL.replace('/target/', '/other/'), json=body).status_code == 400
    saved = client.post(URL, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()['saved_messages'] == 3
    assert client.post(URL, json=body).json()['saved_messages'] == 0
    source_id = saved.json()['saved'][0]
    assert json.loads(client.get(URL + '/' + source_id).json()['content']) == conversation()
    assert remote.get(URL + '/' + source_id).status_code == 403


def test_clear_fences_pending_preview_and_file_contract_rejects_summaries(api):
    client, app, root = api
    response = client.post(URL + '/preview', json={'source': 'chatgpt_file', 'conversations': [conversation()]})
    folder = root / 'graph' / 'target'
    clear_node_memory(str(folder / 'memory.md'), str(folder / 'messages.jsonl'))
    result = client.post(URL, json={'preview_id': response.json()['preview_id']})
    assert result.status_code == 400
    assert client.post(URL + '/preview', json={'source': 'chatgpt_file', 'conversations': [{'summary': 'not original'}]}).status_code == 400
    assert client.post(URL + '/preview', json={'source': 'workbuddy', 'ids': ['one'], 'conversations': [{}]}).status_code == 422


def test_node_source_preserves_archive_unknown_fields_and_commits_reviewed_snapshot(api):
    client, app, root = api
    folder = root / 'graph' / 'source'
    original = {'id': 'old', 'role': 'assistant', 'parts': [{'type': 'text', 'text': 'archived decision'}],
                'created_at': '2026-01-01T00:00:00', 'unknown_original_metadata': {'keep': 'yes'}}
    archive = folder / 'archive' / '2026-01-01'
    archive.mkdir(parents=True)
    (archive / 'messages.jsonl').write_text(json.dumps(original) + '\n', encoding='utf-8')
    selected = client.post(URL + '/preview', json={'source': 'agentpark', 'source_graph': 'graph', 'ids': ['source']})
    assert selected.status_code == 200, selected.text
    (archive / 'messages.jsonl').write_text('', encoding='utf-8')
    saved = client.post(URL, json={'preview_id': selected.json()['preview_id']})
    assert saved.status_code == 200, saved.text
    data = json.loads(client.get(URL + '/' + saved.json()['saved'][0]).json()['content'])
    assert data['records'] == [original]
    assert client.post(URL + '/preview', json={'source': 'agentpark', 'source_graph': 'graph', 'ids': ['target']}).status_code == 400


def test_unknown_source_and_invalid_target_do_not_write(api):
    client, app, root = api
    assert client.post(URL + '/preview', json={'source': 'unknown', 'ids': ['x']}).status_code == 422
    assert client.get(URL.replace('/target/', '/../')).status_code in (404, 400)
    assert client.get(URL.replace('/target/', '/hidden/')).status_code == 404


def test_copying_node_memory_does_not_restore_explicitly_forgotten_history(api):
    from src.long_term_memory.store import MemoryStore
    from src.long_term_memory.contracts import digest
    client, app, root = api
    folder = root / 'graph' / 'source'
    memory = MemoryStore(folder, 'graph', 'source')
    with memory.connect() as db:
        db.execute('INSERT INTO suppressed VALUES(?)', (digest('forgotten-trace'),))
    rows = [{'id': key, 'role': 'user', 'trace_id': trace, 'parts': [{'type': 'text', 'text': key}]} for key, trace in
            [('excluded-message', 'forgotten-trace'), ('retained-message', 'retained-trace')]]
    (folder / 'messages.jsonl').write_text('\n'.join(json.dumps(row) for row in rows), encoding='utf-8')
    response = client.post(URL + '/preview', json={'source': 'agentpark', 'source_graph': 'graph', 'ids': ['source']})
    assert response.status_code == 200, response.text
    assert response.json()['conversations'][0]['excluded_records'] == 1
    saved = client.post(URL, json={'preview_id': response.json()['preview_id']})
    raw = json.loads(client.get(URL + '/' + saved.json()['saved'][0]).json()['content'])
    assert [row['id'] for row in raw['records']] == ['retained-message']


def test_chatgpt_direct_source_lists_previews_commits_and_reads_original(api, monkeypatch):
    from src.conversation_import.chatgpt_desktop import ChatGptDesktopSource
    from src.conversation_import.chatgpt import parse_conversation
    client, app, root = api
    raw = conversation()
    monkeypatch.setattr(ChatGptDesktopSource, 'list_conversations', lambda self: [
        {'id': raw['id'], 'title': raw['title'], 'available': True, 'reason': ''}])
    def read(self, identity):
        assert identity == raw['id']
        return parse_conversation(raw)
    monkeypatch.setattr(ChatGptDesktopSource, 'read', read)
    listed = client.get('/api/conversation-sources/chatgpt/conversations')
    assert listed.status_code == 200 and listed.json()['conversations'][0]['id'] == raw['id']
    prepared = client.post(URL + '/preview', json={'source': 'chatgpt', 'ids': [raw['id']]})
    assert prepared.status_code == 200, prepared.text
    saved = client.post(URL, json={'preview_id': prepared.json()['preview_id']})
    assert saved.status_code == 200, saved.text
    original = client.get(URL + '/' + saved.json()['saved'][0]).json()['content']
    assert json.loads(original) == raw
    assert TestClient(app, client=('192.0.2.1', 4000)).get('/api/conversation-sources/chatgpt/conversations').status_code == 403


def test_node_import_copies_actual_file_without_confirmation_flag(api):
    client, app, root = api
    source = root / 'graph' / 'source'
    attachment = source / 'document.txt'
    binary = '完整附件正文 original-file-739'.encode('utf-8')
    attachment.write_bytes(binary)
    message = {'id': 'with-file', 'role': 'user', 'parts': [
        {'type': 'resource', 'resource': {'id': 'file', 'uri': str(attachment), 'kind': 'doc',
                                         'name': 'document.txt', 'mime': 'text/plain'}}]}
    (source / 'messages.jsonl').write_text(json.dumps(message), encoding='utf-8')
    prepared = client.post(URL + '/preview', json={'source': 'agentpark', 'source_graph': 'graph', 'ids': ['source']})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()['conversations'][0]['attachment_count'] == 1
    attachment.unlink()  # Commit must use the immutable preview bytes, not reread a disappearing source.
    committed = client.post(URL, json={'preview_id': prepared.json()['preview_id']})
    assert committed.status_code == 200, committed.text
    assert committed.json()['copied_attachments'] == 1
    original = client.get(URL + '/' + committed.json()['saved'][0]).json()
    destination = __import__('pathlib').Path(original['attachments'][0]['path'])
    assert destination.is_relative_to(root / 'graph' / 'target')
    assert destination.read_bytes() == binary
