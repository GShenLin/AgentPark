"""Node-owned binary originals with reproducible local file projections."""
import hashlib
import mimetypes
from pathlib import Path
import re
import tempfile

from src.file_transaction import replace_path

SCHEMA = '''
CREATE TABLE IF NOT EXISTS imported_attachment_sets(
 source_id TEXT PRIMARY KEY REFERENCES imported_conversations(id) ON DELETE CASCADE,
 expected_count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS imported_attachments(
 source_id TEXT NOT NULL REFERENCES imported_conversations(id) ON DELETE CASCADE,
 reference TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
 sha256 TEXT NOT NULL, size INTEGER NOT NULL, data BLOB NOT NULL,
 PRIMARY KEY(source_id, reference));
'''


def save_attachments(db, conversation):
    db.execute('INSERT INTO imported_attachment_sets VALUES(?,?)',
               (conversation.source_id, len(conversation.attachment_refs)))
    db.executemany('INSERT INTO imported_attachments VALUES(?,?,?,?,?,?,?)', [
        (conversation.source_id, item.reference, item.name, item.mime, item.sha256, len(item.data), item.data)
        for item in conversation.attachments])


def project_attachments(store, source_id: str) -> list[dict]:
    if not re.fullmatch(r'[a-f0-9]{64}', source_id):
        raise ValueError('Invalid imported source identity')
    root = store.root / 'imported_assets'
    folder = root / source_id
    if root.resolve() != root or folder.resolve() != folder:
        raise ValueError('Attachment directory escapes the node memory directory')
    with store.connect() as db:
        rows = db.execute('''SELECT a.* FROM imported_attachments a JOIN imported_conversations c
            ON c.id=a.source_id WHERE a.source_id=? AND c.forgotten=0 ORDER BY a.reference''', (source_id,)).fetchall()
    files = []
    for row in rows:
        if hashlib.sha256(row['data']).hexdigest() != row['sha256'] or len(row['data']) != row['size']:
            raise ValueError('已入库附件内容校验失败：' + row['name'])
        suffix = Path(row['name']).suffix.lower()
        if not suffix:
            suffix = mimetypes.guess_extension(row['mime']) or ''
        if not re.fullmatch(r'\.[a-zA-Z0-9]{1,12}', suffix):
            suffix = ''
        path = folder / (row['sha256'] + suffix)
        if path.resolve() != path:
            raise ValueError('Attachment file cannot be a symbolic link')
        folder.mkdir(parents=True, exist_ok=True)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != row['sha256']:
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=folder, suffix='.tmp', delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(row['data'])
                replace_path(str(temporary), str(path))
            finally:
                if temporary is not None and temporary.exists():
                    temporary.unlink()
        files.append({key: row[key] for key in ('reference', 'name', 'mime', 'sha256', 'size')} | {'path': str(path)})
    return files
