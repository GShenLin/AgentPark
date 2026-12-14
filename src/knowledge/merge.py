"""Preview-checked, additive source merges. Vectors never cross library boundaries."""
import hashlib
import json
import os
import uuid
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .application_sources import ApplicationSources
from .document_types import EXTENSIONS
from .imported_sources import fingerprint, snapshot


class MergeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    source_ids: list[str] = Field(min_length=1, max_length=100)
    target_id: str = Field(min_length=1)
    revision: str = ''

    @model_validator(mode='after')
    def distinct(self):
        if self.target_id in self.source_ids or len(set(self.source_ids)) != len(self.source_ids):
            raise ValueError('来源知识库不能重复，也不能包含目标知识库')
        return self


class LibraryMerge:
    def __init__(self, catalog):
        self.catalog = catalog
        self.sources = ApplicationSources(catalog.workspace)

    def _files(self, identity, config):
        if config.source_mode != 'directory':
            return []
        root = Path(config.folder).resolve(strict=True)
        files = []
        def fail(error):
            raise error
        for directory, children, names in os.walk(root, onerror=fail, followlinks=False):
            def linked(path):
                return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
            children[:] = [name for name in children if not linked(Path(directory) / name)]
            for name in sorted(names):
                path = Path(directory) / name
                if linked(path) or path.suffix.lower() not in EXTENSIONS or name.startswith('~$'):
                    continue
                files.append({'source': str(path), 'digest': fingerprint(path), 'suffix': path.suffix.lower(),
                              'title': name, 'provenance': [{'library_id': identity, 'path': path.relative_to(root).as_posix()}]})
        return sorted(files, key=lambda item: item['source'])

    def _plan(self, db, request):
        target = self.catalog.get(request.target_id)
        configs = {key: self.catalog.get(key) for key in sorted(request.source_ids)}
        entries, files = [], []
        for identity, config in configs.items():
            entries.extend(dict(row) for row in db.execute('SELECT * FROM entries WHERE library_id=? ORDER BY id', (identity,)))
            files.extend(self._files(identity, config))
            for row in db.execute('SELECT * FROM imports WHERE library_id=? ORDER BY id', (identity,)):
                from .imported_sources import blob_path
                files.append({'source': str(blob_path(self.catalog.workspace, row['digest'], row['suffix'])),
                              'digest': row['digest'], 'suffix': row['suffix'], 'title': row['title'],
                              'provenance': json.loads(row['provenance'])})
        receipts = sorted(tuple(row) for row in db.execute(
            'SELECT epoch,message_id FROM receipts WHERE library_id=?', (request.target_id,)))
        imported = sorted(tuple(row) for row in db.execute(
            'SELECT digest,suffix FROM imports WHERE library_id=?', (request.target_id,)))
        # Pending flags are worker bookkeeping, not source identity.
        for entry in entries:
            entry.pop('pending')
        raw = [request.target_id, target.model_dump(), {key: config.model_dump() for key, config in configs.items()},
               entries, files, receipts, imported]
        revision = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        seen = set(receipts)
        new_messages = duplicate_messages = 0
        for entry in entries:
            for record in json.loads(entry['provenance'])['records']:
                identity = (entry['epoch'], record['id'])
                if identity in seen:
                    duplicate_messages += 1
                else:
                    new_messages += 1
                    seen.add(identity)
        seen_files = set(imported)
        new_files = 0
        for item in files:
            identity = (item['digest'], item['suffix'])
            if identity not in seen_files:
                new_files += 1
                seen_files.add(identity)
        preview = {'revision': revision, 'source_entries': len(entries), 'new_messages': new_messages,
                   'duplicate_messages': duplicate_messages, 'new_files': new_files,
                   'duplicate_files': len(files) - new_files, 'index_configured': target.index_configured}
        return preview, entries, files

    def preview(self, request):
        with self.sources.connect() as db:
            return self._plan(db, request)[0]

    def commit(self, request):
        if not request.revision:
            raise ValueError('请先预览合并结果')
        with self.sources.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            preview, entries, files = self._plan(db, request)
            if preview['revision'] != request.revision:
                raise RuntimeError('知识库资料已变化，请重新预览后合并')
            for entry in entries:
                self._copy_entry(db, entry, request.target_id)
            for item in files:
                snapshot(self.catalog.workspace, Path(item['source']), item['digest'], item['suffix'])
                old = db.execute('SELECT id,provenance FROM imports WHERE library_id=? AND digest=? AND suffix=?',
                                 (request.target_id, item['digest'], item['suffix'])).fetchone()
                provenance = json.loads(old['provenance']) if old else []
                for origin in item['provenance']:
                    if origin not in provenance:
                        provenance.append(origin)
                if old:
                    db.execute('UPDATE imports SET provenance=?,pending=1 WHERE id=?',
                               (json.dumps(provenance, ensure_ascii=False), old['id']))
                else:
                    db.execute('INSERT INTO imports VALUES(?,?,?,?,?,?,1)',
                               (uuid.uuid4().hex, request.target_id, item['digest'], item['suffix'], item['title'],
                                json.dumps(provenance, ensure_ascii=False)))
        return preview

    def _copy_entry(self, db, entry, target):
        provenance = json.loads(entry['provenance'])
        existing = {row[0] for row in db.execute('SELECT message_id FROM receipts WHERE library_id=? AND epoch=?',
                                               (target, entry['epoch']))}
        fresh = [record for record in provenance['records'] if record['id'] not in existing]
        if not fresh:
            return
        provenance = {**provenance, 'records': fresh,
                      'merged_from': [*provenance.get('merged_from', []),
                                      {'library_id': entry['library_id'], 'entry_id': entry['id']}]}
        from .application_sources import snapshot_body
        body = entry['body'] if len(fresh) == len(json.loads(entry['provenance'])['records']) else snapshot_body(
            entry['title'], entry['created_at'], fresh, provenance)
        identity = uuid.uuid4().hex
        db.execute('INSERT INTO entries VALUES(?,?,?,?,?,?,?,1)',
                   (identity, target, entry['epoch'], entry['title'], body,
                    json.dumps(provenance, ensure_ascii=False), entry['created_at']))
        db.executemany('INSERT INTO receipts VALUES(?,?,?,?)',
                       [(entry['epoch'], target, record['id'], identity) for record in fresh])
