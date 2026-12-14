import json

import pytest

from src.web_backend.deletion_undo_store import deletion_undo_store
from src.node_storage.node_session_store import session_directory
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_knowledge_deposit import append_turn
from tests.test_node_message_queue import queue_app
from tests.test_node_session_management import GRAPH, URL, create


def records(path, session):
    file = session_directory(path, session) / 'messages.jsonl'
    return [json.loads(line)['id'] for line in file.read_text(encoding='utf-8').splitlines() if line]


@pytest.mark.parametrize('selection,removed', [
    ({'kind': 'messages', 'message_ids': ['user-1']}, ['user-1']),
    ({'kind': 'messages', 'message_ids': ['assistant-1']}, ['assistant-1']),
    ({'kind': 'messages', 'message_ids': ['user-1', 'assistant-1']}, ['user-1', 'assistant-1']),
    ({'kind': 'turn', 'user_message_id': 'user-1'}, ['user-1', 'assistant-1']),
])
def test_delete_is_session_scoped_and_undo_restores(queue_app, monkeypatch, selection, removed):
    client, _, path = queue_app
    monkeypatch.setattr(deletion_undo_store, 'max_steps', lambda: 5)
    first, second = create(client, 'First'), create(client, 'Second')
    for key in ('default', first, second):
        append_turn(session_directory(path, key), 1)
        append_turn(session_directory(path, key), 2)
    original = records(path, first)
    response = client.post(f'{URL}/{first}/history/delete', params=GRAPH, json=selection)
    assert response.status_code == 200, response.text
    result = response.json()
    assert set(result['message_ids']) == set(removed)
    assert records(path, first) == [key for key in original if key not in removed]
    assert records(path, 'default') == records(path, second) == original
    restored = client.post(f"/api/undo/{result['undo_token']}")
    assert restored.status_code == 200, restored.text
    assert records(path, first) == original
    assert records(path, 'default') == records(path, second) == original


def test_failed_batch_rolls_back_and_invalid_selection_is_rejected(queue_app):
    client, _, path = queue_app
    key = create(client, 'First')
    append_turn(session_directory(path, key), 1)
    endpoint = f'{URL}/{key}/history/delete'
    response = client.post(endpoint, params=GRAPH, json={'kind': 'messages', 'message_ids': ['user-1', 'assistant-1', 'missing']})
    assert response.status_code == 404, response.text
    assert records(path, key) == ['user-1', 'assistant-1']
    for selection in ({'kind': 'messages', 'message_ids': []},
                      {'kind': 'messages', 'message_ids': [' ']},
                      {'kind': 'turn', 'user_message_id': ''},
                      {'kind': 'messages', 'message_ids': ['user-1'], 'session_id': 'default'}):
        assert client.post(endpoint, params=GRAPH, json=selection).status_code == 422
    assert client.post(f'{URL}/{"a" * 32}/history/delete', params=GRAPH,
                       json={'kind': 'messages', 'message_ids': ['user-1']}).status_code == 404


@pytest.mark.parametrize('busy', ['running', 'pending'])
def test_busy_session_is_not_modified(queue_app, busy):
    client, _, path = queue_app
    key = create(client, 'First')
    append_turn(session_directory(path, key), 1)
    item = {'session_id': key, 'payload': {'role': 'user', 'parts': []}}
    state = {'state': 'working', 'inflight': item} if busy == 'running' else {'state': 'idle', 'pending': [item]}
    runtime_state_memory_store.replace(path, state)
    response = client.post(f'{URL}/{key}/history/delete', params=GRAPH,
                           json={'kind': 'messages', 'message_ids': ['user-1']})
    assert response.status_code == 409, response.text
    assert records(path, key) == ['user-1', 'assistant-1']


def test_default_session_supports_deletion_when_idle(queue_app):
    client, _, path = queue_app
    runtime_state_memory_store.replace(path, {'state': 'idle'})
    append_turn(session_directory(path), 1)
    response = client.post(f'{URL}/default/history/delete', params=GRAPH,
                           json={'kind': 'turn', 'user_message_id': 'user-1'})
    assert response.status_code == 200, response.text
    assert records(path, 'default') == []
