"""Durable application snapshots, independent of node memory and index generations."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.sqlite_runtime import connect_sqlite
from .catalog import Catalog


def snapshot_body(title, created, records, provenance):
    from src.message_protocol import envelope_text
    return '\n\n'.join([f'# {title}',
        f"来源：{provenance['graph_id']} / {provenance['node_id']} · 保存于 {created}",
        '以下为选定对话的原文快照；附件仅保留引用，未复制附件文件。',
        *[f"## {record['role']} · {record['created_at']} · 消息 {record['id']}\n\n"
          + envelope_text(record) for record in records]])


class ApplicationSources:
    def __init__(self, workspace: Path):
        self.workspace = Path(workspace)
        self.path = self.workspace / 'data' / 'knowledge' / 'application.sqlite3'

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Serialize WAL bootstrap and schema creation across nodes and processes.
        # Receipt/snapshot transactions below retain SQLite's normal concurrency.
        db = run_with_interprocess_lock(str(self.path.with_suffix('.schema.lock')), self._open)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _open(self):
        db = connect_sqlite(self.path, timeout=30.0, foreign_keys=True, row_factory=sqlite3.Row)
        try:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS entries (
                    id TEXT PRIMARY KEY, library_id TEXT NOT NULL, epoch TEXT NOT NULL,
                    title TEXT NOT NULL, body TEXT NOT NULL, provenance TEXT NOT NULL,
                    created_at TEXT NOT NULL, pending INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS receipts (
                    epoch TEXT NOT NULL, library_id TEXT NOT NULL, message_id TEXT NOT NULL,
                    entry_id TEXT NOT NULL REFERENCES entries(id),
                    PRIMARY KEY(epoch, library_id, message_id));
                CREATE INDEX IF NOT EXISTS entries_library ON entries(library_id, pending);
            ''')
            from .imported_sources import initialize
            initialize(db)
            db.commit()
            return db
        except BaseException:
            db.close()
            raise

    def receipts(self, epoch: str, library_id: str) -> dict[str, str]:
        with self.connect() as db:
            return dict(db.execute('SELECT message_id,entry_id FROM receipts WHERE epoch=? AND library_id=?',
                                   (epoch, library_id)))

    def save(self, library_id: str, epoch: str, title: str, records: list[dict], provenance: dict) -> dict:
        """Snapshot and receipt commit together; retries after a lost response are idempotent."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if Catalog(self.workspace).is_deleted(library_id):
                raise KeyError('知识库已删除，请重新选择')
            existing = dict(db.execute('SELECT message_id,entry_id FROM receipts WHERE epoch=? AND library_id=?',
                                      (epoch, library_id)))
            fresh = [record for record in records if record['id'] not in existing]
            entry_ids = list(dict.fromkeys(existing[record['id']] for record in records if record['id'] in existing))
            if not fresh:
                return {'entry_id': None, 'entry_ids': entry_ids, 'saved_messages': 0, 'skipped_messages': len(records)}
            entry_id = uuid.uuid4().hex
            created = datetime.now(timezone.utc).isoformat()
            source = {**provenance, 'records': fresh, 'epoch': epoch}
            body = snapshot_body(title, created, fresh, provenance)
            db.execute('INSERT INTO entries VALUES(?,?,?,?,?,?,?,1)',
                       (entry_id, library_id, epoch, title, body, json.dumps(source, ensure_ascii=False), created))
            db.executemany('INSERT INTO receipts VALUES(?,?,?,?)',
                           [(epoch, library_id, record['id'], entry_id) for record in fresh])
            return {'entry_id': entry_id, 'entry_ids': [*entry_ids, entry_id], 'saved_messages': len(fresh),
                    'skipped_messages': len(records) - len(fresh)}

    def delete_library(self, catalog: Catalog, key: str):
        from .imported_sources import blob_path

        # Use the same writer transaction as deposits and merges. Once marked,
        # neither can add new sources while the index and catalog are cleaned up.
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            catalog.mark_deleting(key)
            for digest, suffix in db.execute('''
                SELECT digest,suffix FROM imports AS current WHERE library_id=?
                AND NOT EXISTS (SELECT 1 FROM imports AS other WHERE other.library_id<>current.library_id
                                AND other.digest=current.digest AND other.suffix=current.suffix)
            ''', (key,)):
                blob_path(self.workspace, digest, suffix).unlink(missing_ok=True)
            for table in ('receipts', 'entries', 'imports'):
                db.execute(f'DELETE FROM {table} WHERE library_id=?', (key,))

    def get(self, library_id: str, entry_id: str) -> dict:
        with self.connect() as db:
            row = db.execute('SELECT * FROM entries WHERE library_id=? AND id=?', (library_id, entry_id)).fetchone()
        if row is None:
            raise KeyError('应用资料不存在')
        return {**dict(row), 'provenance': json.loads(row['provenance'])}

    def list(self, library_id: str, limit=100) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                'SELECT id,title,created_at,pending FROM entries WHERE library_id=? ORDER BY created_at DESC LIMIT ?',
                (library_id, limit))]

    def pending(self, library_id: str) -> bool:
        with self.connect() as db:
            return db.execute('SELECT 1 FROM entries WHERE library_id=? AND pending=1 UNION ALL '
                              'SELECT 1 FROM imports WHERE library_id=? AND pending=1 LIMIT 1',
                              (library_id, library_id)).fetchone() is not None

    def has_sources(self, library_id: str) -> bool:
        with self.connect() as db:
            return db.execute('SELECT 1 FROM entries WHERE library_id=? UNION ALL '
                              'SELECT 1 FROM imports WHERE library_id=? LIMIT 1',
                              (library_id, library_id)).fetchone() is not None

    def synchronize(self, store, library_id: str):
        """Materialize immutable snapshots for the existing parser. Rebuilds replay the same sources."""
        from .imported_sources import synchronize
        synchronize(self, store, library_id)
        with self.connect() as source_db:
            rows = source_db.execute('SELECT id,title,body FROM entries WHERE library_id=?', (library_id,)).fetchall()
        for row in rows:
            relative = f"@application/{row['id']}.md"
            path = store.directory / 'application' / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.is_file():
                atomic_write_text(str(path), row['body'])
            stat = path.stat()
            with store.connect() as db:
                existing = db.execute('SELECT source_kind,source_id FROM documents WHERE path=?', (relative,)).fetchone()
                if existing and (existing['source_kind'], existing['source_id']) != ('application', row['id']):
                    raise ValueError(f'应用资料路径与目录资料冲突：{relative}')
                db.execute("INSERT INTO documents(path,size,mtime_ns,seen,source_kind,source_id,title) "
                           "VALUES(?,?,?,0,'application',?,?) ON CONFLICT(path) DO NOTHING",
                           (relative, stat.st_size, stat.st_mtime_ns, row['id'], row['title']))
            # A crash before this receipt simply repeats the idempotent registration.
            with self.connect() as source_db:
                source_db.execute('UPDATE entries SET pending=0 WHERE id=?', (row['id'],))
