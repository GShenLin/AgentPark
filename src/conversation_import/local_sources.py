"""Read local conversation owners without changing their sessions or credentials."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
from contextlib import closing

from src.memory_contracts import digest
from .contracts import MAX_IMPORT_BYTES, Conversation, snapshot
from .attachments import Attachment, capture_declared, MAX_SELECTION_BYTES


def record(identity: str, role: str, value: dict) -> dict:
    return {'message_id': identity, 'mapping_id': identity, 'role': role, 'message': value}


def read_jsonl(path: Path) -> list[dict]:
    if path.stat().st_size > MAX_IMPORT_BYTES:
        raise ValueError('Conversation file exceeds 32 MiB; no content was truncated')
    before = path.stat()
    rows = []
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError('Conversation records must be JSON objects')
            rows.append(item)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError('Source conversation changed while reading; retry after it is idle')
    return rows


class WorkBuddySource:
    def __init__(self, root: Path | None = None):
        self.root = (root or Path.home() / '.workbuddy').resolve()

    def _sessions(self) -> list[dict]:
        path = self.root / 'workbuddy.db'
        if not path.is_file():
            raise ValueError('WorkBuddy local conversation database was not found on this device')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('''SELECT id,title,custom_title,status,transport,
                created_at,updated_at FROM sessions WHERE deleted_at IS NULL ORDER BY updated_at DESC''')]

    def _path(self, identity: str) -> Path:
        if not re.fullmatch(r'[a-fA-F0-9-]{36}', identity):
            raise ValueError('Invalid WorkBuddy session identifier')
        matches = list((self.root / 'projects').glob(f'*/{identity}.jsonl'))
        if len(matches) != 1:
            raise ValueError('WorkBuddy session has no unique complete local conversation file')
        path = matches[0].resolve()
        if not path.is_relative_to(self.root / 'projects'):
            raise ValueError('WorkBuddy session file escapes its source directory')
        return path

    def list_conversations(self) -> list[dict]:
        result = []
        for row in self._sessions():
            available = row['transport'] == 'local' and row['status'] == 'completed'
            reason = '' if available else 'Only completed local WorkBuddy sessions can be snapshotted'
            if available:
                try:
                    self._path(row['id'])
                except ValueError as exc:
                    available, reason = False, str(exc)
            result.append({'id': row['id'], 'title': row['custom_title'] or row['title'] or row['id'],
                           'available': available, 'reason': reason, 'updated_at': row['updated_at']})
        return result

    def read(self, identity: str) -> Conversation:
        item = next((row for row in self.list_conversations() if row['id'] == identity), None)
        if item is None:
            raise ValueError('WorkBuddy session no longer exists')
        if not item['available']:
            raise ValueError(item['reason'])
        path = self._path(identity)
        original_stat = path.stat()
        rows = read_jsonl(path)
        records = []
        seen = set()
        for index, row in enumerate(rows):
            # Preserve non-message events (snapshots, tool state, etc.) as explicitly typed evidence.
            key = row.get('id')
            if not isinstance(key, str) or not key:
                key = f'event:{index}'
            if key in seen:
                raise ValueError('Duplicate WorkBuddy record identifier')
            seen.add(key)
            if row.get('sessionId') is not None and row['sessionId'] != identity:
                raise ValueError('WorkBuddy file contains another session')
            role = row.get('role', 'event')
            if not isinstance(role, str):
                raise ValueError('Invalid WorkBuddy record role')
            records.append(record(key, role, row))
        external = {}
        tool_root = path.with_suffix('') / 'tool-results'
        total = path.stat().st_size
        if tool_root.is_dir():
            for evidence in sorted(tool_root.glob('*.txt')):
                if not evidence.resolve().is_relative_to(self.root / 'projects'):
                    raise ValueError('Tool evidence escapes WorkBuddy project directory')
                total += evidence.stat().st_size
                if total > MAX_IMPORT_BYTES:
                    raise ValueError('WorkBuddy source and tool evidence exceed 32 MiB')
                external[evidence.name] = evidence.read_text(encoding='utf-8')
                records.append(record('tool-file:' + digest(evidence.name), 'tool_evidence',
                                      {'file': evidence.name, 'text': external[evidence.name]}))
        raw = {'format': 'workbuddy.local.v1', 'session_id': identity,
               'records': rows, 'tool_results': external}
        final_stat = path.stat()
        if (original_stat.st_size, original_stat.st_mtime_ns) != (final_stat.st_size, final_stat.st_mtime_ns):
            raise RuntimeError('WorkBuddy source changed during snapshot; retry when idle')
        return capture_declared(snapshot('workbuddy', identity, item['title'], raw, records,
                        non_text=sum(row.get('role') == 'event' for row in records),
                        scope='all_local_records_and_text_tool_results'), self.root)


class NodeMemorySource:
    def __init__(self, core, request):
        self.core, self.request = core, request

    def read_node(self, graph: str, node: str) -> Conversation:
        from src.node_storage.node_memory_paths import iter_archive_date_dirs
        from src.node_storage.node_memory_store import current_node_memory_paths
        from src.node_storage.node_config_service import node_config_service
        from src.node_storage.node_memory_transaction import run_memory_transaction

        self.core.node_ops.require_node_visible(node, graph, self.request)
        graph, node, path = self.core.node_ops._node_config_for_visibility(graph, node)
        config = node_config_service.read_strict(path)
        if config.get('state') == 'working':
            raise RuntimeError('Wait until the source node is idle before importing its memory')
        directory = Path(path).parent

        def capture():
            paths = [Path(folder) / 'messages.jsonl' for folder in iter_archive_date_dirs(str(directory), reverse=False)]
            current = current_node_memory_paths(str(directory / 'memory.md'), str(directory / 'messages.jsonl'))
            paths.append(Path(current['messages_path']))
            rows, seen = [], set()
            for file in paths:
                if not file.is_file():
                    continue
                if not file.resolve().is_relative_to(directory.resolve()):
                    raise ValueError('Node history file escapes its memory directory')
                for row in read_jsonl(file):
                    if not isinstance(row.get('id'), str) or not row['id'] or not isinstance(row.get('role'), str):
                        raise ValueError('Node history record is missing a stable ID or role')
                    if row['id'] in seen:
                        raise ValueError('Duplicate node history record ID')
                    seen.add(row['id'])
                    rows.append(row)
            imported, notes, suppressed, assets = [], [], set(), []
            database = directory / 'long_term_memory' / 'state.sqlite3'
            if database.is_file():
                with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
                    db.execute('BEGIN')
                    if db.execute('SELECT graph_id,node_id FROM owner').fetchone() != (graph, node):
                        raise ValueError('Source memory database does not belong to the selected node')
                    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if 'imported_conversations' in tables:
                        imported = [json.loads(row[0]) for row in db.execute(
                            'SELECT raw FROM imported_conversations WHERE forgotten=0 ORDER BY id')]
                    if 'imported_attachments' in tables:
                        size = 0
                        for row in db.execute('''SELECT a.reference,a.name,a.mime,a.data
                            FROM imported_attachments a JOIN imported_conversations c ON c.id=a.source_id
                            WHERE c.forgotten=0 ORDER BY a.source_id,a.reference'''):
                            size += len(row[3])
                            if size > MAX_SELECTION_BYTES:
                                raise ValueError('来源智能体的导入附件超过 128 MiB，请分别选择来源会话')
                            assets.append(Attachment(*row))
                    notes = [dict(zip(('id', 'content', 'created_at'), row)) for row in db.execute(
                        'SELECT id,content,created_at FROM notes ORDER BY id')]
                    suppressed = {row[0] for row in db.execute('SELECT id FROM suppressed')}
            retained, legacy_trace = [], ''
            for row in rows:
                if row['role'] == 'user':
                    legacy_trace = row['id']
                trace = row.get('trace_id') or legacy_trace
                if not trace or digest(trace) not in suppressed:
                    retained.append(row)
            excluded = len(rows) - len(retained)
            rows = retained
            records = [record(row['id'], row['role'], row) for row in rows]
            records.extend(record('import:' + digest(raw), 'imported_evidence', raw) for raw in imported)
            records.extend(record('note:' + row['id'], 'memory_note', row) for row in notes)
            raw = {'format': 'agentpark.node-memory.v1', 'graph_id': graph, 'node_id': node,
                   'records': rows, 'imported_sources': imported, 'notes': notes, 'excluded_records': excluded}
            return capture_declared(snapshot('agentpark', digest([graph, node]), f'{graph} / {node}', raw, records,
                            non_text=sum(any(part.get('type') == 'resource' for part in row.get('parts', [])) for row in rows),
                            scope='non_forgotten_node_history_active_imports_and_notes', excluded_records=excluded), directory, assets)

        return run_memory_transaction(str(directory / 'memory.md'), str(directory / 'messages.jsonl'), capture)
