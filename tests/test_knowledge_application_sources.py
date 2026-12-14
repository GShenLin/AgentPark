import threading
from pathlib import Path

import pytest

from src.knowledge.application_sources import ApplicationSources
from src.knowledge.catalog import Catalog
from src.knowledge.contracts import LibraryConfig, LibraryUpdate
from src.knowledge.database import Database
from src.knowledge.indexer import embed_pending
from src.knowledge.parser import parse_pending
from src.knowledge.retrieval import search, read_chunk
from src.knowledge.scanner import begin_scan, scan, prune
from src.knowledge.source_reader import read_source
from src.knowledge.skill_contracts import ReadPassage
from src.node_storage.node_memory_store import clear_node_memory
from tests.test_knowledge_pipeline import TestEmbedder
from tests.test_node_knowledge_deposit import deposit, command


@pytest.mark.parametrize('mode', ['directory', 'application'])
def test_app_sources_reuse_parser_retrieval_survive_prune_clear_and_rebuild(deposit, tmp_path, mode):
    folder = tmp_path / 'notes'
    folder.mkdir()
    (folder / 'external.md').write_text('physics energy', encoding='utf-8')
    catalog = Catalog(tmp_path)
    config = LibraryConfig(name='应用资料', source_mode=mode, folder=str(folder) if mode == 'directory' else '',
                           embedding_url='http://localhost:1111/v1', embedding_model='test', dimensions=8)
    key = catalog.create(config)['id']
    result = deposit.save(command(deposit, key), running=False)
    sources = ApplicationSources(tmp_path)
    store = Database(catalog.directory(key))
    store.initialize()
    stop = threading.Event()
    sources.synchronize(store, key)
    assert sources.pending(key) is False
    begin_scan(store)
    if mode == 'directory':
        scan(store, folder, stop)
    prune(store, stop)
    parse_pending(store, config, stop)
    embedder = TestEmbedder()
    embed_pending(store, config, stop, embedder)
    hit = search(store, config, 'feline', mode='semantic', embedder=embedder)['matches'][0]
    assert hit['source_kind'] == 'application'
    assert hit['source_id'] == result['entry_id']
    assert read_chunk(store, hit['chunk_id'])['source_id'] == result['entry_id']
    source = read_source(store, config, ReadPassage(action='read', library_id=key, document_id=hit['document_id']))
    assert source['source_id'] == result['entry_id']
    assert source['source_kind'] == 'application'
    assert search(store, config, 'original', mode='keyword')['matches']
    count = len(embedder.calls)
    sources.synchronize(store, key)
    parse_pending(store, config, stop)
    embed_pending(store, config, stop, embedder)
    assert len(embedder.calls) == count
    clear_node_memory(str(deposit.directory / 'memory.md'), str(deposit.directory / 'messages.jsonl'))
    assert search(store, config, 'original', mode='keyword')['matches']
    # A new embedding generation must replay the canonical snapshot, even after memory clear.
    catalog.update(key, LibraryUpdate(**{**config.model_dump(), 'embedding_model': 'new-model'}))
    rebuilt = Database(catalog.directory(key))
    rebuilt.initialize()
    sources.synchronize(rebuilt, key)
    parse_pending(rebuilt, catalog.get(key), stop)
    embed_pending(rebuilt, catalog.get(key), stop, embedder)
    assert search(rebuilt, catalog.get(key), 'original', mode='keyword')['matches']
    assert sources.get(key, result['entry_id'])['provenance']['records'][0]['id'] == 'user-0'


def test_application_library_requires_no_folder_and_directory_still_requires_one():
    common = dict(name='test', embedding_url='http://localhost/v1', embedding_model='test')
    assert LibraryConfig(**common, source_mode='application').folder == ''
    with pytest.raises(ValueError, match='资料文件夹'):
        LibraryConfig(**common)
    with pytest.raises(ValueError, match='不接受目录'):
        LibraryConfig(**common, source_mode='application', folder='C:/somewhere')


@pytest.mark.parametrize('kind', ['index', 'application'])
def test_concurrent_first_database_open_serializes_wal_and_schema(tmp_path, kind):
    from concurrent.futures import ThreadPoolExecutor
    for iteration in range(4):
        root = tmp_path / str(iteration)
        barrier = threading.Barrier(4)

        def open_database(_):
            barrier.wait()
            if kind == 'index':
                store = Database(root)
                store.initialize()
                return store.status()['status']
            return ApplicationSources(root).pending('library')

        with ThreadPoolExecutor(max_workers=4) as pool:
            assert list(pool.map(open_database, range(4))) == (['idle'] * 4 if kind == 'index' else [False] * 4)


def test_supervisor_recovers_saved_sources_and_indexes_subsequent_deposits(deposit, tmp_path):
    import json
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from src.knowledge.service import KnowledgeService
    from tests.test_node_knowledge_deposit import append_turn

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'data': [{'index': i, 'embedding': [1.0, 0.2, 0.1, 0, 0, 0, 0, 0]}
                                                  for i, _ in enumerate(payload['input'])]}).encode())

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    service = KnowledgeService(tmp_path)
    try:
        key = service.catalog.create(LibraryConfig(name='saved chats', source_mode='application',
            embedding_url=f'http://127.0.0.1:{server.server_port}/v1', embedding_model='local', dimensions=8))['id']
        first = deposit.save(command(deposit, key), running=False)
        # Simulate a save followed by application exit before the supervisor starts.
        service.close()
        service = KnowledgeService(tmp_path)
        service.start()
        store = service.store(key)

        def wait_for_documents(expected):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                status = store.status()
                if status['status'] == 'failed':
                    pytest.fail(str(status))
                if status['status'] == 'completed' and status['documents'].get('ready') == expected:
                    return
                time.sleep(0.1)
            pytest.fail(f'index timed out: {status}, supervisor={service.error}')

        wait_for_documents(1)
        assert search(store, service.catalog.get(key), 'original', mode='keyword')['matches']
        append_turn(deposit.directory, 3)
        assert deposit.save(command(deposit, key), running=False)['saved_messages'] == 2
        wait_for_documents(2)
        assert not service.application_sources.pending(key)
        assert service.application_sources.get(key, first['entry_id'])['body']
    finally:
        service.close()
        server.shutdown()
        server.server_close()
