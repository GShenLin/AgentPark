import json
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.knowledge.catalog import Catalog
from src.knowledge.contracts import LibraryConfig, LibraryUpdate
from src.knowledge.database import Database
from src.knowledge.merge import LibraryMerge, MergeRequest
from src.knowledge.application_sources import ApplicationSources
from src.knowledge.parser import parse_pending
from src.knowledge.indexer import embed_pending
from tests.test_knowledge_pipeline import TestEmbedder
from src.knowledge.retrieval import search
from src.knowledge.scanner import begin_scan, prune
from src.knowledge.source_paths import document_path
from src.knowledge.service import KnowledgeService
from src.web_backend.knowledge_api import register_knowledge_routes
from tests.test_node_knowledge_deposit import deposit, command, append_turn


def libraries(tmp_path):
    catalog = Catalog(tmp_path)
    keys = [catalog.create(LibraryConfig(name=name, source_mode='application'))['id'] for name in ('source', 'target')]
    return catalog, *keys


def test_merge_partial_duplicates_receipts_provenance_and_retry(tmp_path, deposit):
    catalog, source, target = libraries(tmp_path)
    original = deposit.save(command(deposit, source), running=False)
    deposit.save(command(deposit, target, scope='selected', turn_ids=['user-0']), running=False)
    merger = LibraryMerge(catalog)
    request = MergeRequest(source_ids=[source], target_id=target)
    preview = merger.preview(request)
    assert (preview['new_messages'], preview['duplicate_messages']) == (4, 2)
    merger.commit(request.model_copy(update={'revision': preview['revision']}))
    assert deposit.preview(target, running=False)['new_messages'] == 0
    entries = deposit.sources.list(target)
    merged = [deposit.sources.get(target, entry['id']) for entry in entries if entry['id'] != original['entry_id']]
    copied = next(entry for entry in merged if entry['provenance'].get('merged_from'))
    assert 'user-0' not in copied['body']
    assert 'user-1' in copied['body']
    assert copied['provenance']['graph_id'] == 'graph'
    assert copied['provenance']['merged_from'] == [{'library_id': source, 'entry_id': original['entry_id']}]
    assert len(deposit.sources.list(source)) == 1
    assert merger.preview(request)['new_messages'] == 0
    with pytest.raises(RuntimeError, match='重新预览'):
        merger.commit(request.model_copy(update={'revision': preview['revision']}))


def test_changed_source_rejects_commit_without_partial_writes(tmp_path, deposit):
    catalog, source, target = libraries(tmp_path)
    deposit.save(command(deposit, source), running=False)
    merger = LibraryMerge(catalog)
    request = MergeRequest(source_ids=[source], target_id=target)
    preview = merger.preview(request)
    append_turn(deposit.directory, 3)
    deposit.save(command(deposit, source), running=False)
    with pytest.raises(RuntimeError):
        merger.commit(request.model_copy(update={'revision': preview['revision']}))
    assert deposit.sources.list(target) == []


def test_file_merge_deduplicates_preserves_files_and_rebuilds_target(tmp_path):
    catalog, _, target = libraries(tmp_path)
    folder = tmp_path / 'files'
    folder.mkdir()
    source_file = folder / 'original.md'
    source_file.write_text('knowledge merge durable original', encoding='utf-8')
    (folder / 'duplicate.md').write_text('knowledge merge durable original', encoding='utf-8')
    source = catalog.create(LibraryConfig(name='files', folder=str(folder), embedding_url='http://localhost:1', embedding_model='source-model'))['id']
    merger = LibraryMerge(catalog)
    request = MergeRequest(source_ids=[source], target_id=target)
    preview = merger.preview(request)
    assert (preview['new_files'], preview['duplicate_files']) == (1, 1)
    merger.commit(request.model_copy(update={'revision': preview['revision']}))
    assert source_file.read_text(encoding='utf-8') == 'knowledge merge durable original'
    source_file.unlink()
    sources = ApplicationSources(tmp_path)
    config = LibraryUpdate(name='target', source_mode='application', embedding_url='http://localhost:1', embedding_model='target-model', dimensions=8)
    catalog.update(target, config)
    store = Database(catalog.directory(target))
    store.initialize()
    sources.synchronize(store, target)
    begin_scan(store)
    prune(store, threading.Event())
    docs = store.documents()['items']
    assert len(docs) == 1
    with store.connect() as db:
        row = db.execute('SELECT * FROM documents').fetchone()
    assert document_path(store, config, row).read_text(encoding='utf-8') == 'knowledge merge durable original'
    assert len(docs[0]['provenance']) == 2
    parse_pending(store, config, threading.Event())
    embedder = TestEmbedder()
    embed_pending(store, config, threading.Event(), embedder)
    hit = search(store, config, 'knowledge', mode='keyword')['matches'][0]
    assert hit['source_kind'] == 'imported'
    assert len(hit['provenance']) == 2
    assert catalog.get(target).embedding_model == 'target-model'
    assert catalog.get(source).embedding_model == 'source-model'
    # Replaying immutable sources in another generation must retain original provenance.
    catalog.update(target, LibraryUpdate(**{**config.model_dump(), 'embedding_model': 'next'}))
    rebuilt = Database(catalog.directory(target))
    rebuilt.initialize()
    sources.synchronize(rebuilt, target)
    assert rebuilt.documents()['items'][0]['provenance'] == docs[0]['provenance']


def test_merge_transaction_rolls_back_on_receipt_failure(tmp_path, deposit):
    catalog, source, target = libraries(tmp_path)
    deposit.save(command(deposit, source), running=False)
    merger = LibraryMerge(catalog)
    request = MergeRequest(source_ids=[source], target_id=target)
    preview = merger.preview(request)
    with deposit.sources.connect() as db:
        db.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON receipts BEGIN SELECT RAISE(ABORT, 'disk failure'); END")
    with pytest.raises(Exception, match='disk failure'):
        merger.commit(request.model_copy(update={'revision': preview['revision']}))
    assert deposit.sources.list(target) == []
    assert len(deposit.sources.list(source)) == 1


def test_merge_api_authorization_and_strict_contracts(tmp_path):
    service = KnowledgeService(tmp_path)
    app = FastAPI()
    register_knowledge_routes(app, service)
    remote = TestClient(app, client=('192.0.2.1', 1234))
    local = TestClient(app, client=('127.0.0.1', 1234))
    assert remote.post('/api/knowledge/merge/preview', json={'source_ids': ['a'], 'target_id': 'b'}).status_code == 403
    assert local.post('/api/knowledge/merge/preview', json={'source_ids': ['a'], 'target_id': 'a'}).status_code == 422
    assert local.post('/api/knowledge/merge/preview', json={'source_ids': ['missing'], 'target_id': 'also-missing'}).status_code == 404
