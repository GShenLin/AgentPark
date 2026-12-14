"""Native session originals must retain events and remain distinct from cloud Chat."""
import json
from pathlib import Path
import sqlite3

import pytest

from src.conversation_import.desktop_sources import ClaudeCodeSource, CodexLocalSource


def write_events(path: Path, events: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(event, ensure_ascii=False) for event in events), encoding='utf-8')


@pytest.fixture
def codex(tmp_path):
    identity = 'session-one'
    path = tmp_path / 'sessions' / '2026' / 'rollout.jsonl'
    events = [
        {'type': 'session_meta', 'payload': {'id': identity, 'original_metadata': ['preserve']}},
        {'type': 'response_item', 'payload': {'role': 'user', 'content': [{'type': 'text', 'text': '原始需求'}]}},
        {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': {'deep': ['tool evidence']}}},
    ]
    write_events(path, events)
    with sqlite3.connect(tmp_path / 'state_5.sqlite') as db:
        db.execute('CREATE TABLE threads(id,rollout_path,title,archived,updated_at)')
        db.execute('INSERT INTO threads VALUES(?,?,?,?,?)', (identity, str(path), '本地 Work', 0, 100))
    with sqlite3.connect(tmp_path / 'thread_history_1.sqlite') as db:
        db.execute('CREATE TABLE thread_turns(thread_id,status)')
        db.execute('INSERT INTO thread_turns VALUES(?,?)', (identity, 'completed'))
    return CodexLocalSource(tmp_path), identity, path, events


def test_codex_preserves_all_original_events_and_distinguishes_chat(codex):
    source, identity, path, events = codex
    before = path.read_bytes()
    assert source.list_conversations()[0]['available'] is True
    snapshot = source.read(identity)
    assert snapshot.provider == 'codex_local'
    assert snapshot.scope == 'all_persisted_local_rollout_events'
    assert snapshot.raw['records'] == events
    assert len(snapshot.records) == 3
    assert path.read_bytes() == before


def test_codex_rejects_active_missing_and_outside_sources(codex, tmp_path):
    source, identity, path, events = codex
    with sqlite3.connect(tmp_path / 'thread_history_1.sqlite') as db:
        db.execute("UPDATE thread_turns SET status='inProgress'")
    assert source.list_conversations()[0]['available'] is False
    with pytest.raises(RuntimeError, match='idle'):
        source.read(identity)
    with sqlite3.connect(tmp_path / 'thread_history_1.sqlite') as db:
        db.execute("UPDATE thread_turns SET status='completed'")
    with sqlite3.connect(tmp_path / 'state_5.sqlite') as db:
        db.execute('UPDATE threads SET rollout_path=?', (str(tmp_path / 'outside.jsonl'),))
    assert source.list_conversations()[0]['available'] is False
    with pytest.raises(ValueError, match='outside'):
        source.read(identity)
    with pytest.raises(ValueError, match='Unknown'):
        source.read('unlisted')


def test_codex_rejects_wrong_identity_schema_and_mid_read_activity(codex, monkeypatch):
    source, identity, path, events = codex
    events[0]['payload']['id'] = 'another-session'
    write_events(path, events)
    with pytest.raises(ValueError, match='identity'):
        source.read(identity)
    events[0]['payload']['id'] = identity
    events.append({'type': 'unknown', 'payload': ['unsupported']})
    write_events(path, events)
    with pytest.raises(ValueError, match='schema'):
        source.read(identity)
    write_events(path, events[:-1])
    states = iter([set(), {identity}])
    monkeypatch.setattr(source, '_active', lambda: next(states))
    with pytest.raises(RuntimeError, match='became active'):
        source.read(identity)


def test_claude_code_retains_original_nonmessage_events_and_roles(tmp_path):
    identity = 'claude-session'
    events = [
        {'type': 'queue-operation', 'sessionId': identity, 'content': 'queued instruction'},
        {'type': 'user', 'sessionId': identity, 'message': {'role': 'user', 'content': '完整中文原文'}},
        {'type': 'assistant', 'sessionId': identity, 'unknown': {'nested': True},
         'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'call-1'}]}},
    ]
    path = tmp_path / 'projects' / 'project' / f'{identity}.jsonl'
    write_events(path, events)
    write_events(tmp_path / 'history.jsonl', [{'sessionId': identity, 'display': '本机会话标题'}])
    before = path.read_bytes()
    source = ClaudeCodeSource(tmp_path)
    assert source.list_conversations()[0]['title'] == '本机会话标题'
    snapshot = source.read(identity)
    assert snapshot.provider == 'claude_code'
    assert snapshot.raw['records'] == events
    assert [row['role'] for row in snapshot.records] == ['event', 'user', 'assistant']
    assert path.read_bytes() == before
    events[1]['sessionId'] = 'another-session'
    write_events(path, events)
    with pytest.raises(ValueError, match='another session'):
        source.read(identity)
    write_events(tmp_path / 'projects' / 'duplicate' / f'{identity}.jsonl', events)
    with pytest.raises(ValueError, match='Duplicate'):
        source.list_conversations()
