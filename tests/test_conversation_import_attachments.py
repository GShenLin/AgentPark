import base64
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path

import pytest

from src.conversation_import.attachments import Attachment, AttachmentRef, attach, local_attachment
from src.conversation_import.chatgpt import parse_conversation
from src.conversation_import.chatgpt_attachments import download_attachment
from src.conversation_import.chatgpt_desktop import ChatGptDesktopSource
from src.conversation_import.staging import PreviewStore
from src.conversation_import.store import ImportedConversations
from src.conversation_import.runtime import harness_memory_context
from src.long_term_memory.cloning import clone_memory
from src.long_term_memory.retrieval import MemoryReader
from src.providers.curl_types import CurlResponse
from src.node_storage.node_memory_store import clear_node_memory
from tests.test_conversation_import import conversation, store


def with_image():
    raw = conversation()
    raw['mapping']['u']['message']['metadata']['attachments'] = [
        {'id': 'file_picture', 'name': '原图.png', 'mimeType': 'image/png'}]
    raw['mapping']['u']['message']['content'] = {'content_type': 'multimodal_text', 'parts': [
        '请记住原图', {'content_type': 'image_asset_pointer', 'asset_pointer': 'sediment://file_picture'}]}
    return parse_conversation(raw)


def test_realtime_voice_nested_pointer_is_one_binary_reference():
    raw = conversation()
    raw['mapping']['u']['message']['content'] = {'content_type': 'multimodal_text', 'parts': [{
        'content_type': 'real_time_user_audio_video_asset_pointer',
        'audio_asset_pointer': {'content_type': 'audio_asset_pointer',
                                'asset_pointer': 'sediment://file_voice', 'format': 'wav'}}]}
    item = parse_conversation(raw)
    assert [ref.reference for ref in item.attachment_refs] == ['sediment://file_voice']


def test_protected_content_stays_inside_native_sdk():
    class App:
        def get(self, operation, **kwargs):
            return {'download_url': 'https://chatgpt.com/backend-api/estuary/content?id=image'}
        def download_content(self, url):
            return b'\x00\xfforiginal', 'image/png'
    class NoExternalRequest:
        def request(self, **kwargs):
            pytest.fail('Protected content must use native App authentication')
    asset = download_attachment(App(), 'chat', AttachmentRef('sediment://file_image', 'image.png'), NoExternalRequest())
    assert asset.data == b'\x00\xfforiginal'


def test_reference_only_source_cannot_be_previewed_or_committed(tmp_path):
    item = with_image()
    assert len(item.attachment_refs) == 1
    with pytest.raises(ValueError, match='附件'):
        PreviewStore().put(('g', 'n', 'epoch'), [item])
    imports = ImportedConversations(store(tmp_path))
    with pytest.raises(ValueError, match='附件'):
        imports.save([item])
    assert imports.list() == []


def test_binary_original_is_copied_verified_repaired_cloned_and_cleared(tmp_path):
    item = with_image()
    binary = b'\x89PNG\r\n\x1a\n\x00\xfforiginal-binary'
    item = attach(item, [Attachment('sediment://file_picture', '原图.png', 'image/png', binary)])
    assert item.preview()['attachment_count'] == 1 and item.preview()['assets_included'] is True
    memory = store(tmp_path)
    saved = ImportedConversations(memory).save([item])
    assert saved['copied_attachments'] == 1 and saved['attachment_bytes'] == len(binary)
    page = MemoryReader(memory).read(item.source_id, 0, 10000, True)
    path = Path(page['attachments'][0]['path'])
    assert path.is_relative_to(memory.node_dir)
    assert path.read_bytes() == binary
    assert json.loads(page['content']) == item.raw
    path.write_bytes(b'corrupted projection')
    assert ImportedConversations(memory).save([item])['skipped'] == [item.source_id]
    assert path.read_bytes() == binary
    clone_memory(str(memory.node_dir), str(tmp_path / 'clone'), 'graph', 'graph', 'node', 'clone')
    clone = store(tmp_path, 'clone')
    cloned = MemoryReader(clone).read(item.source_id, 0, 10000, True)
    assert Path(cloned['attachments'][0]['path']).is_relative_to(clone.node_dir)
    assert Path(cloned['attachments'][0]['path']).read_bytes() == binary
    harness_memory_context(str(memory.node_dir))
    index = json.loads((memory.root / 'imported_views/index.json').read_text(encoding='utf-8'))
    assert index[0]['attachments'][0]['path'] == str(path)
    clear_node_memory(str(memory.node_dir / 'memory.md'), str(memory.node_dir / 'messages.jsonl'))
    assert not path.exists()
    assert Path(cloned['attachments'][0]['path']).read_bytes() == binary


def test_inline_binary_is_retained_and_local_reads_do_not_escape_source(tmp_path):
    raw = conversation()
    data = b'\x00\x80\xff'
    raw['mapping']['u']['message']['content']['parts'] = [
        {'content_type': 'image_asset_pointer', 'asset_pointer': 'data:image/png;base64,' + base64.b64encode(data).decode()}]
    item = parse_conversation(raw)
    assert item.attachments[0].data == data
    root = tmp_path / 'source'
    root.mkdir()
    outside = tmp_path / 'outside.bin'
    outside.write_bytes(data)
    with pytest.raises(ValueError, match='来源'):
        local_attachment(AttachmentRef(str(outside), 'outside.bin'), root)


def test_download_uses_native_file_api_and_curl_without_credentials_or_unsafe_redirects():
    class App:
        def get(self, operation, **kwargs):
            assert operation == 'file' and kwargs == {'identity': 'chat', 'file_id': 'file_picture'}
            return {'status': 'success', 'download_url': 'https://files.oaiusercontent.com/original?signed=temporary'}
    class Transport:
        def __init__(self, response):
            self.response, self.calls = response, []
        def request(self, **kwargs):
            self.calls.append(kwargs)
            assert 'headers' not in kwargs and kwargs['follow_redirects'] is False
            return self.response
    ref = AttachmentRef('sediment://file_picture', 'image.png')
    transport = Transport(CurlResponse('', 200, {'content-type': 'image/png'}, b'\xff\x00image'))
    assert download_attachment(App(), 'chat', ref, transport).data == b'\xff\x00image'
    for location in ['http://127.0.0.1/private', 'https://attacker.invalid/file']:
        transport = Transport(CurlResponse('', 302, {'location': location}))
        with pytest.raises(ValueError, match='下载来源'):
            download_attachment(App(), 'chat', ref, transport)
        assert len(transport.calls) == 1


def test_native_read_downloads_all_declared_attachments_before_returning(monkeypatch):
    raw = with_image().raw
    raw['id'] = '6ae6d609-dc2c-83e8-8663-2fe58ebd6bde'
    class App:
        def get(self, operation, **kwargs):
            assert operation == 'read'
            return raw
    @contextmanager
    def session():
        yield App()
    calls = []
    def download(app, identity, ref):
        calls.append(ref.reference)
        return Attachment(ref.reference, ref.name, 'image/png', b'actual bytes')
    monkeypatch.setattr('src.conversation_import.chatgpt_desktop.download_attachment', download)
    item = ChatGptDesktopSource(session).read(raw['id'])
    assert calls == ['sediment://file_picture']
    assert item.attachments[0].data == b'actual bytes'
    def failed(*args):
        raise ValueError('附件已过期')
    monkeypatch.setattr('src.conversation_import.chatgpt_desktop.download_attachment', failed)
    with pytest.raises(ValueError, match='过期'):
        ChatGptDesktopSource(session).read(raw['id'])
