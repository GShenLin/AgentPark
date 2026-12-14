"""Immutable file snapshots used by merges, independent of index generations."""
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS imports (
        id TEXT PRIMARY KEY, library_id TEXT NOT NULL, digest TEXT NOT NULL,
        suffix TEXT NOT NULL, title TEXT NOT NULL, provenance TEXT NOT NULL,
        pending INTEGER NOT NULL DEFAULT 1, UNIQUE(library_id,digest,suffix))''')


def fingerprint(path: Path) -> str:
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def blob_path(workspace: Path, digest: str, suffix: str) -> Path:
    return workspace / 'data' / 'knowledge' / 'sources' / f'{digest}{suffix}'


def snapshot(workspace: Path, source: Path, digest: str, suffix: str):
    destination = blob_path(workspace, digest, suffix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=destination.parent)
    try:
        with os.fdopen(fd, 'wb') as output, source.open('rb') as incoming:
            shutil.copyfileobj(incoming, output)
        if fingerprint(Path(temporary)) != digest:
            raise RuntimeError('合并期间源文件发生变化，请重新预览')
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def synchronize(sources, store, library_id):
    with sources.connect() as db:
        rows = db.execute('SELECT * FROM imports WHERE library_id=?', (library_id,)).fetchall()
    for row in rows:
        relative = f"@imported/{row['id']}{row['suffix']}"
        path = store.directory / 'imported' / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            source = blob_path(sources.path.parents[2], row['digest'], row['suffix'])
            # Publish an index projection only after verifying the durable snapshot.
            temporary = path.with_suffix(path.suffix + '.tmp')
            shutil.copyfile(source, temporary)
            if fingerprint(temporary) != row['digest']:
                temporary.unlink()
                raise ValueError('合并资料快照校验失败')
            os.replace(temporary, path)
        stat = path.stat()
        with store.connect() as db:
            db.execute("INSERT INTO documents(path,size,mtime_ns,seen,source_kind,source_id,title,provenance) "
                       "VALUES(?,?,?,0,'imported',?,?,?) ON CONFLICT(path) DO UPDATE SET provenance=excluded.provenance",
                       (relative, stat.st_size, stat.st_mtime_ns, row['id'], row['title'], row['provenance']))
        with sources.connect() as db:
            db.execute('UPDATE imports SET pending=0 WHERE id=?', (row['id'],))
