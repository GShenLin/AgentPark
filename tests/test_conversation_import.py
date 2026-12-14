import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.conversation_import.chatgpt import parse_conversation
from src.conversation_import.local_sources import WorkBuddySource
from src.conversation_import.runtime import harness_memory_context
from src.conversation_import.staging import PreviewStore
from src.conversation_import.store import ImportedConversations
from src.long_term_memory.cloning import clone_memory
from src.long_term_memory.retrieval import MemoryReader
from src.long_term_memory.settings import MemorySettings
from src.long_term_memory.store import MemoryStore, invalidate_node_memory
from src.long_term_memory.tools import forget_node_memory
from src.node_storage.node_memory_store import clear_node_memory


def conversation(identity='chat-1', text='精确方案 secret-choice-739', large=False):
    def message(key, role, body):
        return {'id': key, 'author': {'role': role}, 'create_time': None,
                'content': {'content_type': 'text', 'parts': [body]},
                'metadata': {'preserved_unknown_field': {'x': 1}}}
    return {'id': identity, 'title': '方案讨论', 'current_node': 'a2', 'unknown': ['keep', {'everything': True}],
            'mapping': {
                'root': {'id': 'root', 'parent': None, 'children': ['u'], 'message': None},
                'u': {'id': 'u', 'parent': 'root', 'children': ['a1', 'a2'], 'message': message('u', 'user', '问题')},
                'a1': {'id': 'a1', 'parent': 'u', 'children': [], 'message': message('a1', 'assistant', text)},
                'a2': {'id': 'a2', 'parent': 'u', 'children': [],
                       'message': message('a2', 'assistant', '其他回答' * (10000 if large else 1))}}}


def store(tmp_path, name='node'):
    return MemoryStore(tmp_path / name, 'graph', name)


def read_all(reader, identity):
    content, offset = '', 0
    while True:
        page = reader.read(identity, offset, 500, True)
        content += page['content']
        if page['next_offset'] is None:
            return json.loads(content)
        assert page['next_offset'] > offset
        offset = page['next_offset']


def test_lossless_all_branches_and_unbounded_original_pagination(tmp_path):
    raw = conversation(large=True)
    source = parse_conversation(raw)
    assert source.branches == 2
    assert len(source.records) == 3
    memory = store(tmp_path)
    imports = ImportedConversations(memory)
    result = imports.save([source])
    assert result['saved_messages'] == 3
    reader = MemoryReader(memory)
    assert read_all(reader, source.source_id) == raw
    hit = reader.search('secret-choice-739')['matches'][0]
    assert hit['matches'][0]['message_id'] == 'a1'  # Non-current branch is searchable.
    assert hit['source_id'] == source.source_id
    assert memory.publication() is None  # Recall does not require model consolidation.


@pytest.mark.parametrize('mutate', [
    lambda raw: raw['mapping']['u'].update(parent='absent'),
    lambda raw: raw['mapping']['root'].update(children=[]),
    lambda raw: raw.update(current_node='missing'),
    lambda raw: raw['mapping']['a2']['message'].update(id='a1'),
    lambda raw: raw.update(page_info={'has_next_page': True, 'has_previous_page': False}),
    lambda raw: raw['mapping']['u'].update(children=['a1', 'a1', 'a2']),
])
def test_incomplete_or_corrupt_mapping_is_rejected(mutate):
    raw = conversation()
    mutate(raw)
    with pytest.raises(ValueError):
        parse_conversation(raw)


def test_dedup_versions_forgetting_and_node_isolation(tmp_path):
    memory = store(tmp_path)
    imports = ImportedConversations(memory)
    first = parse_conversation(conversation())
    second = parse_conversation(conversation(text='revised-choice'))
    assert imports.save([first])['saved'] == [first.source_id]
    assert imports.save([first])['skipped'] == [first.source_id]
    imports.save([second])
    assert len(imports.list()) == 2
    agent = SimpleNamespace(_agentpark_memory_reader=MemoryReader(memory))
    forget_node_memory(first.source_id, agent)
    assert imports.save([first])['forgotten'] == [first.source_id]
    assert agent._agentpark_memory_reader.search('secret-choice-739')['total'] == 0
    with pytest.raises(ValueError, match='forgotten'):
        agent._agentpark_memory_reader.read(first.source_id)
    with pytest.raises(ValueError):
        MemoryReader(store(tmp_path, 'other')).read(second.source_id)


def test_search_pagination_reaches_every_matching_import(tmp_path):
    memory = store(tmp_path)
    ImportedConversations(memory).save([parse_conversation(conversation(str(i))) for i in range(24)])
    reader = MemoryReader(memory)
    first = reader.search('secret-choice', limit=20)
    assert first['total'] == 24 and first['next_offset'] == 20
    second = reader.search('secret-choice', limit=20, offset=first['next_offset'])
    assert len(second['matches']) == 4 and second['next_offset'] is None
    catalog = read_all(reader, ImportedConversations(memory).catalog_id)
    assert len(catalog['conversations']) == 24


def test_clone_retains_originals_derived_reset_preserves_and_full_reset_removes(tmp_path):
    memory = store(tmp_path)
    item = parse_conversation(conversation())
    ImportedConversations(memory).save([item])
    clone_memory(str(memory.node_dir), str(tmp_path / 'copy'), 'graph', 'graph', 'node', 'copy')
    copied = store(tmp_path, 'copy')
    assert read_all(MemoryReader(copied), item.source_id) == item.raw
    invalidate_node_memory(str(memory.node_dir), reset=True)
    assert len(ImportedConversations(memory).list()) == 1
    context = harness_memory_context(str(memory.node_dir))
    assert 'catalog' in context
    views = memory.root / 'imported_views'
    index = json.loads((views / 'index.json').read_text(encoding='utf-8'))
    assert json.loads(Path(index[0]['original']).read_text(encoding='utf-8')) == item.raw
    clear_node_memory(str(memory.node_dir / 'memory.md'), str(memory.node_dir / 'messages.jsonl'))
    assert ImportedConversations(memory).list() == []
    assert not views.exists()
    assert len(ImportedConversations(copied).list()) == 1


def test_native_node_can_recall_imports_with_auto_consolidation_disabled(tmp_path, monkeypatch):
    from src.long_term_memory import service
    memory = store(tmp_path)
    ImportedConversations(memory).save([parse_conversation(conversation())])
    monkeypatch.setattr(service, 'configured_settings', lambda: MemorySettings(enabled=False))
    messages = []
    agent = SimpleNamespace(Message=lambda *args, **kwargs: messages.append((args, kwargs)))
    service.prepare_node_memory(agent, node_dir=str(memory.node_dir), graph_id='graph', node_id='node', role='system')
    assert 'imported_count' in messages[0][0][1]
    assert messages[0][1]['persist'] is False
    assert agent._agentpark_memory_reader.search('secret-choice')['total'] == 1


def test_preview_is_target_bound_and_expires(tmp_path, monkeypatch):
    import src.conversation_import.staging as staging
    clock = [10.0]
    monkeypatch.setattr(staging.time, 'monotonic', lambda: clock[0])
    previews = PreviewStore()
    token = previews.put(('graph', 'node', 'epoch'), [parse_conversation(conversation())])
    with pytest.raises(ValueError, match='Target'):
        previews.get(token, ('graph', 'node', 'changed'))
    assert previews.get(token, ('graph', 'node', 'epoch')).conversations[0].title == '方案讨论'
    clock[0] += 601
    with pytest.raises(ValueError, match='expired'):
        previews.get(token, ('graph', 'node', 'epoch'))


def test_workbuddy_reads_complete_local_records_and_tool_files_read_only(tmp_path):
    identity = '9d774e95-14b1-4e37-b865-12ff0f20dcb6'
    with sqlite3.connect(tmp_path / 'workbuddy.db') as db:
        db.execute('CREATE TABLE sessions(id,title,custom_title,status,transport,created_at,updated_at,deleted_at)')
        db.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,NULL)', (identity, 'local chat', None, 'completed', 'local', 1, 2))
    project = tmp_path / 'projects' / 'project'
    project.mkdir(parents=True)
    path = project / f'{identity}.jsonl'
    raw = [{'id': 'one', 'type': 'message', 'sessionId': identity, 'role': 'user', 'content': [{'text': 'original'}]},
           {'id': 'two', 'type': 'file-history-snapshot', 'snapshot': {'anything': 'preserved'}}]
    text = '\n'.join(json.dumps(row) for row in raw)
    path.write_text(text, encoding='utf-8')
    evidence = project / identity / 'tool-results'
    evidence.mkdir(parents=True)
    (evidence / 'call-render.txt').write_text('full tool evidence', encoding='utf-8')
    source = WorkBuddySource(tmp_path)
    assert source.list_conversations()[0]['available']
    imported = source.read(identity)
    assert imported.raw['records'] == raw
    assert imported.raw['tool_results'] == {'call-render.txt': 'full tool evidence'}
    assert len(imported.records) == 3
    assert path.read_text(encoding='utf-8') == text
    with pytest.raises(ValueError):
        source.read('../private')
