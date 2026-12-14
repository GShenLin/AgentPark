import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from src.file_transaction import run_with_interprocess_lock
from src.sqlite_runtime import connect_sqlite

from .contracts import LibraryConfig, LibraryUpdate, checked_folder


class Catalog:
    """Owner-only configuration; secrets never enter public payloads or skill output."""

    def __init__(self, workspace: Path):
        self.workspace = Path(workspace)
        self.path = self.workspace / ".auth" / "knowledge.sqlite3"

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return run_with_interprocess_lock(str(self.path.with_suffix('.schema.lock')), self._connect)

    def _connect(self):
        db = connect_sqlite(self.path, timeout=15.0)
        db.execute("CREATE TABLE IF NOT EXISTS libraries(id TEXT PRIMARY KEY, config TEXT NOT NULL)")
        if 'generation' not in {row[1] for row in db.execute('PRAGMA table_info(libraries)')}:
            db.execute('ALTER TABLE libraries ADD COLUMN generation INTEGER NOT NULL DEFAULT 0')
        db.execute('CREATE TABLE IF NOT EXISTS index_configs('
                   'library_id TEXT NOT NULL,generation INTEGER NOT NULL,config TEXT NOT NULL,'
                   'PRIMARY KEY(library_id,generation))')
        # Retain only the ID after cleanup so ownership markers cannot recreate the library.
        db.execute('CREATE TABLE IF NOT EXISTS deleted_libraries(id TEXT PRIMARY KEY)')
        # Rename the persisted visibility setting once, including archived configs.
        # Runtime contracts accept only allow_mcp; no legacy request alias is kept.
        for table in ('libraries', 'index_configs'):
            db.execute(f"UPDATE {table} SET config=json_remove("
                       "json_set(config,'$.allow_mcp',json(config -> '$.allow_agents')),'$.allow_agents') "
                       "WHERE json_type(config,'$.allow_agents') IS NOT NULL "
                       "AND json_type(config,'$.allow_mcp') IS NULL")
        db.commit()
        return db

    def list(self, *, include_deleting=False) -> list[dict]:
        with closing(self.connect()) as db:
            rows = db.execute('SELECT libraries.id,config,generation,deleted_libraries.id IS NOT NULL '
                              'FROM libraries LEFT JOIN deleted_libraries USING(id) '
                              'WHERE ? OR deleted_libraries.id IS NULL ORDER BY libraries.rowid', (include_deleting,))
            return [{**self.public(key, LibraryConfig.model_validate_json(raw), generation),
                     **({'deleting': True} if deleting else {})} for key, raw, generation, deleting in rows]

    def get(self, key: str) -> LibraryConfig:
        return self.resolve(key)[0]

    def resolve(self, key: str) -> tuple[LibraryConfig, Path]:
        """Read configuration and its index generation from one catalog snapshot."""
        with closing(self.connect()) as db:
            row = db.execute('SELECT config,generation FROM libraries WHERE id=? '
                             'AND id NOT IN (SELECT id FROM deleted_libraries)', (key,)).fetchone()
        if row is None:
            raise KeyError("知识库不存在")
        directory = self.index_root(key)
        if row[1]:
            directory = directory / 'generations' / str(row[1])
        return LibraryConfig.model_validate_json(row[0]), directory

    def index_root(self, key: str) -> Path:
        return self.workspace / 'data' / 'knowledge' / key

    def with_index_lock(self, key: str, operation):
        # Keep the lock outside the index tree so deletion never removes its own lock.
        # Bound the number of lock files: read-only MCP requests accept arbitrary IDs.
        bucket = hashlib.sha256(key.encode()).hexdigest()[:2]
        lock = self.path.parent / 'knowledge-index-locks' / f'{bucket}.lock'
        return run_with_interprocess_lock(str(lock), operation)

    def read_index(self, key: str, read):
        return self.with_index_lock(key, lambda: read(*self.resolve(key)))

    def deleted_ids(self) -> set[str]:
        if not self.path.exists():
            return set()
        with closing(self.connect()) as db:
            return {key for (key,) in db.execute('SELECT id FROM deleted_libraries')}

    def is_deleted(self, key: str) -> bool:
        if not self.path.exists():
            return False
        with closing(self.connect()) as db:
            return db.execute('SELECT 1 FROM deleted_libraries WHERE id=?', (key,)).fetchone() is not None

    def deletion_pending(self, key: str) -> bool:
        with closing(self.connect()) as db:
            row = db.execute('SELECT deleted_libraries.id IS NOT NULL FROM libraries '
                             'LEFT JOIN deleted_libraries USING(id) WHERE libraries.id=?', (key,)).fetchone()
        if row is None:
            raise KeyError('知识库不存在')
        return bool(row[0])

    def mark_deleting(self, key: str):
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO deleted_libraries SELECT id FROM libraries WHERE id=?', (key,))

    def finish_delete(self, key: str):
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM index_configs WHERE library_id=?', (key,))
            db.execute('DELETE FROM libraries WHERE id=?', (key,))

    def create(self, config: LibraryConfig) -> dict:
        if config.source_mode == "directory":
            config = config.model_copy(update={"folder": checked_folder(config.folder)})
        key = uuid.uuid4().hex
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO libraries(id,config) VALUES(?,?)", (key, config.model_dump_json()))
        return self.public(key, config)

    def update(self, key: str, update: LibraryUpdate) -> dict:
        previous = self.get(key)
        raw = update.model_dump()
        if raw["api_key_alias"] is None:
            raw["api_key_alias"] = previous.api_key_alias
        if raw['source_mode'] == 'directory':
            raw['folder'] = checked_folder(raw['folder'])
        config = LibraryConfig.model_validate(raw)
        # Configuration remains editable. A different embedding/chunk space gets
        # a fresh directory; prior generations stay intact for recovery.
        index_fields = ('source_mode', 'folder', 'dimensions', 'chunk_size', 'chunk_overlap', 'spreadsheet_header_row')
        index_changed = config.embedding_identity != previous.embedding_identity or any(
            getattr(config, field) != getattr(previous, field) for field in index_fields)
        with closing(self.connect()) as db, db:
            self.write_config(db, key, config, index_changed=index_changed)
            generation = db.execute('SELECT generation FROM libraries WHERE id=?', (key,)).fetchone()[0]
        return {**self.public(key, config, generation), 'index_changed': index_changed}

    @staticmethod
    def write_config(db, key: str, config: LibraryConfig, *, index_changed: bool):
        if index_changed:
            db.execute('INSERT OR REPLACE INTO index_configs SELECT id,generation,config FROM libraries WHERE id=?', (key,))
        db.execute('UPDATE libraries SET config=?,generation=generation+? WHERE id=?',
                   (config.model_dump_json(), int(index_changed), key))

    def directory(self, key: str) -> Path:
        return self.resolve(key)[1]

    def rename(self, key: str, name: str) -> dict:
        with closing(self.connect()) as db, db:
            changed = db.execute("UPDATE libraries SET config=json_set(config,'$.name',?) WHERE id=? "
                                 'AND id NOT IN (SELECT id FROM deleted_libraries)', (name, key))
            if not changed.rowcount:
                raise KeyError("知识库不存在")
        return {"name": name}

    def bind_dimensions(self, key: str, dimensions: int) -> LibraryConfig:
        """Called by the worker or idle service under its writer lock."""
        from .database import Database
        from .vectors import VectorIndex

        config = self.get(key)
        updated = LibraryConfig.model_validate({**config.model_dump(), "dimensions": dimensions})
        directory = self.directory(key)
        store = Database(directory)
        if dimensions != config.dimensions and store.path.exists():
            with store.connect() as db:
                if db.execute("SELECT 1 FROM chunks WHERE embedded=1 LIMIT 1").fetchone():
                    raise ValueError(f"模型实际返回 {dimensions} 维，已有索引为 {config.dimensions} 维；请创建新知识库重建索引")
        if store.path.exists():
            VectorIndex.bind_empty_dimensions(directory, dimensions)
        if dimensions != config.dimensions:
            with closing(self.connect()) as db, db:
                # Keep metadata that may have changed while the worker was binding dimensions.
                (raw,) = db.execute("UPDATE libraries SET config=json_set(config,'$.dimensions',?) "
                                    "WHERE id=? RETURNING config", (dimensions, key)).fetchone()
                updated = LibraryConfig.model_validate_json(raw)
        return updated

    @staticmethod
    def public(key: str, config: LibraryConfig, generation: int = 0) -> dict:
        return {"id": key, **config.model_dump(), "has_api_key": bool(config.api_key_alias),
                'index_generation': generation, 'index_configured': config.index_configured}
