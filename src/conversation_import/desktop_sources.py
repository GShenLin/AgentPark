"""Native persisted-session adapters. App cloud chats remain a distinct source."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from .contracts import Conversation, snapshot
from .local_sources import read_jsonl, record
from .attachments import capture_declared


class CodexLocalSource:
    def __init__(self, root: Path | None = None):
        self.root = (root or Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')).resolve()

    def _rows(self) -> list[dict]:
        database = self.root / 'state_5.sqlite'
        if not database.is_file():
            raise ValueError('The local Work/Codex conversation database was not found')
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT id,rollout_path,title,archived,updated_at FROM threads ORDER BY updated_at DESC')]

    def _path(self, row: dict) -> Path:
        path = Path(row['rollout_path']).resolve()
        if not any(path.is_relative_to(self.root / folder) for folder in ('sessions', 'archived_sessions')):
            raise ValueError('Work/Codex conversation path is outside its session directories')
        if not path.is_file():
            raise ValueError('Original local Work/Codex conversation file is missing')
        return path

    def _active(self) -> set[str]:
        path = self.root / 'thread_history_1.sqlite'
        if not path.is_file():
            raise ValueError('Local Work/Codex turn status database is missing; idle state cannot be verified')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            return {row[0] for row in db.execute("SELECT DISTINCT thread_id FROM thread_turns WHERE status='inProgress'")}

    def list_conversations(self) -> list[dict]:
        active = self._active()
        result = []
        for row in self._rows():
            available, reason = row['id'] not in active, ''
            if not available:
                reason = 'Wait until this Work/Codex conversation is idle'
            else:
                try:
                    self._path(row)
                except ValueError as exc:
                    available, reason = False, str(exc)
            result.append({'id': row['id'], 'title': row['title'] or row['id'], 'available': available,
                           'reason': reason, 'archived': bool(row['archived']), 'updated_at': row['updated_at']})
        return result

    def read(self, identity: str) -> Conversation:
        row = next((row for row in self._rows() if row['id'] == identity), None)
        if row is None:
            raise ValueError('Unknown local Work/Codex conversation')
        if identity in self._active():
            raise RuntimeError('Wait until the source Work/Codex conversation is idle')
        rows = read_jsonl(self._path(row))
        if not rows or rows[0].get('type') != 'session_meta' or not isinstance(rows[0].get('payload'), dict):
            raise ValueError('Work/Codex session metadata is missing')
        if rows[0]['payload'].get('id') != identity:
            raise ValueError('Work/Codex session identity does not match its database')
        records = []
        for index, event in enumerate(rows):
            if not isinstance(event.get('type'), str) or not isinstance(event.get('payload'), dict):
                raise ValueError('Unsupported Work/Codex event schema; refusing to drop records')
            role = event['payload'].get('role', 'event')
            if not isinstance(role, str):
                raise ValueError('Invalid Work/Codex event role')
            records.append(record(f'event:{index}', role, event))
        if identity in self._active():
            raise RuntimeError('Source Work/Codex conversation became active while reading; retry after it is idle')
        raw = {'format': 'codex.local.v1', 'thread_id': identity, 'records': rows}
        return capture_declared(snapshot('codex_local', identity, row['title'] or identity, raw, records,
                        scope='all_persisted_local_rollout_events'), self.root)


class ClaudeCodeSource:
    def __init__(self, root: Path | None = None):
        self.root = (root or Path.home() / '.claude').resolve()

    def _files(self) -> dict[str, Path]:
        folder = self.root / 'projects'
        if not folder.is_dir():
            raise ValueError('Claude Code local session directory was not found')
        result = {}
        for path in folder.glob('*/*.jsonl'):
            identity = path.stem
            if identity in result:
                raise ValueError('Duplicate Claude Code session IDs across projects')
            if not path.resolve().is_relative_to(folder):
                raise ValueError('Claude Code session path escapes its projects directory')
            result[identity] = path
        return result

    def list_conversations(self) -> list[dict]:
        titles = {}
        history = self.root / 'history.jsonl'
        if history.is_file():
            for row in read_jsonl(history):
                if isinstance(row.get('sessionId'), str) and isinstance(row.get('display'), str):
                    titles.setdefault(row['sessionId'], row['display'])
        return [{'id': identity, 'title': titles.get(identity, identity), 'available': True, 'reason': '',
                 'updated_at': path.stat().st_mtime} for identity, path in sorted(
                    self._files().items(), key=lambda item: item[1].stat().st_mtime, reverse=True)]

    def read(self, identity: str) -> Conversation:
        files = self._files()
        if identity not in files:
            raise ValueError('Unknown Claude Code session')
        rows = read_jsonl(files[identity])
        records = []
        for index, event in enumerate(rows):
            if not isinstance(event.get('type'), str):
                raise ValueError('Claude Code event type is missing')
            if event.get('sessionId') is not None and event['sessionId'] != identity:
                raise ValueError('Claude Code file contains another session')
            message = event.get('message')
            role = message.get('role', 'event') if isinstance(message, dict) else 'event'
            if not isinstance(role, str):
                raise ValueError('Claude Code event role is invalid')
            records.append(record(f'event:{index}', role, event))
        title = next(row['title'] for row in self.list_conversations() if row['id'] == identity)
        raw = {'format': 'claude-code.local.v1', 'session_id': identity, 'records': rows}
        return capture_declared(snapshot('claude_code', identity, title, raw, records,
                        scope='all_persisted_local_session_events'), self.root)
