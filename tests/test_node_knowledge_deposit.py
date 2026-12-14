import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.knowledge.deposit_marker import FILENAME, read_epoch
from src.web_backend.node_knowledge_deposit import DepositRequest, NodeKnowledgeDeposit
from src.node_storage.node_memory_store import append_node_memory_entry, clear_node_memory


def append_turn(directory, number):
    for role in ('user', 'assistant'):
        append_node_memory_entry(str(directory / 'memory.md'), str(directory / 'messages.jsonl'), role, {
            'id': f'{role}-{number}', 'role': role, 'created_at': f'2026-10-28T10:{number:02d}:00+08:00',
            'parts': [{'type': 'text', 'text': f'cats original {role} {number}'}],
        })


@pytest.fixture
def deposit(tmp_path):
    directory = tmp_path / 'graphs' / 'graph' / 'node'
    directory.mkdir(parents=True)
    for i in range(3):
        append_turn(directory, i)
    return NodeKnowledgeDeposit(tmp_path, directory, 'graph', 'node')


def command(deposit, library='lib', **changes):
    preview = deposit.preview(library, running=False)
    return DepositRequest(library_id=library, epoch=preview['epoch'], revision=preview['revision'],
                          title='聊天快照', **changes)


def test_repeat_and_incremental_deposit_only_marks_successfully_saved_messages(deposit):
    first = deposit.save(command(deposit), running=False)
    assert first['saved_messages'] == 6
    snapshot = deposit.sources.get('lib', first['entry_id'])
    repeat = deposit.save(command(deposit), running=False)
    assert repeat['saved_messages'] == 0
    assert repeat['skipped_messages'] == 6
    assert repeat['entry_ids'] == [first['entry_id']]
    append_turn(deposit.directory, 3)
    incremental = deposit.save(command(deposit), running=False)
    assert (incremental['saved_messages'], incremental['skipped_messages']) == (2, 6)
    assert len(deposit.sources.list('lib')) == 2
    assert deposit.preview('lib', running=False)['new_messages'] == 0
    assert deposit.sources.get('lib', first['entry_id']) == snapshot


def test_noncontiguous_selection_does_not_skip_older_turns_and_libraries_are_independent(deposit):
    result = deposit.save(command(deposit, scope='selected', turn_ids=['user-1']), running=False)
    assert result['saved_messages'] == 2
    preview = deposit.preview('lib', running=False)
    assert [t['new_messages'] for t in preview['turns']] == [2, 0, 2]
    assert deposit.save(command(deposit), running=False)['saved_messages'] == 4
    assert deposit.save(command(deposit, 'other'), running=False)['saved_messages'] == 6


def test_clear_retires_marker_but_preserves_sources_and_allows_same_ids_again(deposit):
    old_command = command(deposit)
    saved = deposit.save(old_command, running=False)
    original = deposit.sources.get('lib', saved['entry_id'])
    assert read_epoch(deposit.directory) == old_command.epoch
    clear_node_memory(str(deposit.directory / 'memory.md'), str(deposit.directory / 'messages.jsonl'))
    assert not (deposit.directory / FILENAME).exists()
    assert deposit.sources.get('lib', saved['entry_id']) == original
    with pytest.raises(RuntimeError, match='清理'):
        deposit.save(old_command, running=False)
    empty = deposit.preview('lib', running=False)
    assert empty['epoch'] != old_command.epoch
    assert empty['marked_messages'] == 0
    # Restored/imported messages with identical IDs belong to the new memory epoch.
    append_turn(deposit.directory, 0)
    assert deposit.save(command(deposit), running=False)['saved_messages'] == 2
    assert len(deposit.sources.list('lib')) == 2


def test_atomic_failure_rolls_back_both_source_and_receipts(deposit):
    payload = command(deposit)
    with deposit.sources.connect() as db:
        db.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON receipts BEGIN SELECT RAISE(ABORT, 'disk failure'); END")
    with pytest.raises(Exception, match='disk failure'):
        deposit.save(payload, running=False)
    assert deposit.sources.list('lib') == []
    assert deposit.sources.receipts(payload.epoch, 'lib') == {}
    with deposit.sources.connect() as db:
        db.execute('DROP TRIGGER reject_receipt')
    assert deposit.save(payload, running=False)['saved_messages'] == 6


def test_concurrent_double_submission_creates_one_snapshot(deposit):
    payload = command(deposit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: deposit.save(payload, running=False), range(2)))
    assert sorted(item['saved_messages'] for item in results) == [0, 6]
    assert len(deposit.sources.list('lib')) == 1


def test_changed_preview_and_incomplete_turns_are_rejected(deposit):
    payload = command(deposit)
    append_turn(deposit.directory, 3)
    with pytest.raises(RuntimeError, match='变化'):
        deposit.save(payload, running=False)
    preview = deposit.preview('lib', running=True)
    assert [t['complete'] for t in preview['turns']] == [True, True, True, False]
    running = DepositRequest(library_id='lib', title='snapshot', epoch=preview['epoch'], revision=preview['revision'])
    assert deposit.save(running, running=True)['saved_messages'] == 6
    assert deposit.save(command(deposit), running=False)['saved_messages'] == 2


@pytest.mark.parametrize('scope,extra,expected', [
    ('latest', {}, ['user-2', 'assistant-2']),
    ('time', {'since': '2026-10-28T02:01:00Z', 'until': '2026-10-28T02:01:59Z'}, ['user-1', 'assistant-1']),
])
def test_range_selection_uses_complete_turns(deposit, scope, extra, expected):
    result = deposit.save(command(deposit, scope=scope, **extra), running=False)
    records = deposit.sources.get('lib', result['entry_id'])['provenance']['records']
    assert [item['id'] for item in records] == expected


def test_archive_rotation_preserves_marks_and_sources(deposit):
    original = deposit.save(command(deposit), running=False)
    archive = deposit.directory / 'archive' / '2026-10-28'
    archive.mkdir(parents=True)
    (deposit.directory / 'messages.jsonl').rename(archive / 'messages.jsonl')
    (deposit.directory / 'messages.jsonl').write_text('', encoding='utf-8')
    assert deposit.preview('lib', running=False)['new_messages'] == 0
    assert deposit.save(command(deposit), running=False)['entry_ids'] == [original['entry_id']]


def test_duplicate_message_ids_are_reported_instead_of_silent_data_loss(deposit):
    path = deposit.directory / 'messages.jsonl'
    record = json.loads(path.read_text(encoding='utf-8').splitlines()[0])
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(record) + '\n')
    with pytest.raises(ValueError, match='重复消息'):
        deposit.preview('lib', running=False)


def test_standalone_assistant_messages_are_saved_without_tool_or_metadata_logs(tmp_path):
    directory = tmp_path / 'node'
    directory.mkdir()
    for role in ('assistant', 'tool', 'metadata'):
        append_node_memory_entry(str(directory / 'memory.md'), str(directory / 'messages.jsonl'), role, {
            'id': role, 'parts': [{'type': 'text', 'text': role + ' body'}],
        })
    deposit = NodeKnowledgeDeposit(tmp_path, directory, 'graph', 'node')
    result = deposit.save(command(deposit), running=False)
    assert result['saved_messages'] == 1
    records = deposit.sources.get('lib', result['entry_id'])['provenance']['records']
    assert [record['id'] for record in records] == ['assistant']
    assert all('turn_summary' not in record for record in records)
