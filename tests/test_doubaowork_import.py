from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from src.conversation_import.attachments import attach
from src.conversation_import.doubaowork import DoubaoWorkSource, parse_snapshot
from src.conversation_import.doubaowork_attachments import copy_attachments
from src.conversation_import.doubaowork_connection import DoubaoWorkSession, native_target
from src.conversation_import.store import ImportedConversations
from src.long_term_memory.store import MemoryStore
from src.providers.curl_types import CurlResponse
from tests.test_chatgpt_desktop_import import FakeSocket


def message(identity='11', index='1', role=1):
    return {'conversation_id': '123', 'message_id': identity, 'index_in_conv': index,
            'user_type': role, 'content_type': 9999, 'ext': {'is_finish': '1'}, 'regen_msg_list': [],
            'content_block': [{'content': {'text_block': {'text': '原文' * 12000}, 'pc_event_block': ''},
                               'is_finish': role == 2}], 'unknown_original': {'keep': True}}


def info():
    return {'conversation_info': {'conversation_id': '123', 'name': '测试',
                                  'latest_index': '7', 'update_time': '1794000000000'}}


def page(messages, more=False, regenerated=None):
    return {'messages': messages, 'has_more': more, 'regen_messages': regenerated or {}}


def raw():
    return {'provider': 'doubaowork', 'conversation_id': '123', 'info': info(),
            'message_pages': [page([message()])]}


class FakeApp:
    def __init__(self, replies):
        self.replies, self.calls = iter(replies), []

    def get(self, operation, **parameters):
        self.calls.append((operation, parameters))
        return deepcopy(next(self.replies))


def source_for(app):
    @contextmanager
    def session():
        yield app
    return DoubaoWorkSource(session)


def test_complete_pages_and_regenerations_preserve_originals():
    older, newer, regenerated = message(), message('17', '7', 2), message('18', '7', 2)
    newer['regen_msg_list'] = [{'msg_id_list': ['17']}, {'msg_id_list': ['18']}]
    # A branch referenced on page one is returned on the next page.
    pages = [page([newer], True), page([older], regenerated={'18': regenerated})]
    app = FakeApp([info(), *pages, info()])
    item = source_for(app).read('123')
    assert item.raw['message_pages'] == pages
    assert [r['message_id'] for r in item.records] == ['11', '17', '18']
    assert item.records[0]['message'] == older
    assert item.branches == 2
    assert app.calls[2] == ('messages', {'identity': '123', 'cursor': '7'})


@pytest.mark.parametrize('change', [
    lambda r: r['message_pages'][-1].update(has_more=True),
    lambda r: r['message_pages'][-1].update(has_more='false'),
    lambda r: r['message_pages'].append(None),
    lambda r: r['message_pages'][0]['messages'][0].update(conversation_id='456'),
    lambda r: r['message_pages'][0]['messages'][0].update(index_in_conv=1),
    lambda r: r['message_pages'][0]['messages'][0].update(content_type=1),
    lambda r: r['message_pages'][0]['messages'][0]['ext'].update(need_lazy_load='1'),
    lambda r: r['message_pages'][0]['messages'][0]['ext'].update(is_finish='0'),
    lambda r: r['message_pages'][0]['messages'][0].update(regen_msg_list=[{'msg_id_list': ['999']}]),
    lambda r: r['message_pages'][0].update(regen_messages={'12': message('13')}),
])
def test_incomplete_or_invalid_originals_rejected(change):
    data = raw()
    change(data)
    with pytest.raises(ValueError):
        parse_snapshot(data)


def test_user_default_finish_flag_is_not_an_active_response():
    assert len(parse_snapshot(raw()).records) == 1
    data = raw()
    data['message_pages'][0]['messages'][0]['user_type'] = 2
    with pytest.raises(ValueError, match='仍在生成'):
        parse_snapshot(data)


def test_native_plain_text_content_is_kept_without_conversion():
    data = raw()
    original = data['message_pages'][0]['messages'][0]
    original.update(content_type=1, content=json.dumps({'text': '原生文本'}), content_block=[])
    assert parse_snapshot(data).records[0]['message'] == original
    original['content'] = json.dumps({'text': 'x', 'attachment': 'unhandled'})
    with pytest.raises(ValueError, match='文本消息结构'):
        parse_snapshot(data)


def test_stalled_page_and_changed_conversation_rejected():
    app = FakeApp([info(), page([message()], True), page([message()])])
    with pytest.raises(ValueError, match='游标未前进'):
        source_for(app).read('123')
    changed = info()
    changed['conversation_info']['latest_index'] = '8'
    with pytest.raises(RuntimeError, match='变化'):
        source_for(FakeApp([info(), page([message()]), changed])).read('123')


def test_transient_request_metadata_does_not_duplicate_same_memory():
    first, second = info(), info()
    first['conversation_info']['trace_map'] = {'request_id': 'request-1'}
    second['conversation_info']['trace_map'] = {'request_id': 'request-2'}
    a = source_for(FakeApp([first, page([message()]), first])).read('123')
    b = source_for(FakeApp([second, page([message()]), second])).read('123')
    assert a.raw != b.raw and a.source_id == b.source_id
    changed = message()
    changed['unknown_original'] = {'keep': 'changed'}
    c = source_for(FakeApp([second, page([changed]), second])).read('123')
    assert c.source_id != a.source_id


def list_page(ids, more=False, cursor='0', pin=1):
    return {'cells': [{'conversation': {'conversation_id': i, 'name': i}} for i in ids],
            'has_more': more, 'next_conv_version': cursor, 'extra': {'pc_pin_query_type': pin}}


def test_list_pinned_normal_and_archived_pages():
    app = FakeApp([list_page(['1'], True, '0', 1), list_page(['2'], True, '3'),
                   list_page(['3']), list_page(['4'])])
    rows = source_for(app).list_conversations()
    assert [r['id'] for r in rows] == ['1', '2', '3', '4']
    assert rows[-1]['archived'] is True
    assert app.calls[1][1] == {'cursor': '0', 'pin': 1, 'archived': False}
    with pytest.raises(ValueError, match='重复'):
        source_for(FakeApp([list_page(['1']), list_page(['1'])])).list_conversations()
    with pytest.raises(ValueError, match='未前进'):
        source_for(FakeApp([list_page(['1'], True, '0', 0)])).list_conversations()


def file_conversation(path):
    data = raw()
    data['message_pages'][0]['messages'][0]['content_block'].append({
        'content': {'local_file_block': {'path': str(path), 'name': path.name}}, 'is_finish': True})
    return parse_snapshot(data)


def test_attachment_bytes_and_originals_round_trip_without_source_file(tmp_path):
    root = tmp_path / 'DoubaoWork'
    root.mkdir()
    file = root / 'clip.mp4'
    binary = b'\x00\xff\x01original-video'
    file.write_bytes(binary)
    item = file_conversation(file)
    refs, assets = copy_attachments(item, root)
    item = attach(replace(item, attachment_refs=refs), assets)
    file.unlink()
    target = tmp_path / 'target'
    store = ImportedConversations(MemoryStore(target, 'graph', 'node'))
    saved = store.save([item])
    assert saved['copied_attachments'] == 1 and saved['attachment_bytes'] == len(binary)
    result = store.read(item.source_id, 0, 1000000, True)
    assert json.loads(result['content']) == item.raw
    copied = Path(result['attachments'][0]['path'])
    assert copied.is_relative_to(target) and copied.read_bytes() == binary
    assert store.save([item])['skipped'] == [item.source_id]


def test_missing_outside_and_unsupported_files_fail_but_tool_paths_are_not_files(tmp_path):
    root = tmp_path / 'DoubaoWork'
    root.mkdir()
    outside = tmp_path / 'private.txt'
    outside.write_text('private', encoding='utf-8')
    for path in (outside, root / 'missing.txt'):
        with pytest.raises(ValueError, match='来源文件目录'):
            copy_attachments(file_conversation(path), root)
    data = raw()
    blocks = data['message_pages'][0]['messages'][0]['content_block']
    blocks.append({'content': {'file_operation_block': {'path': str(outside)}}})
    assert copy_attachments(parse_snapshot(data), root) == ((), ())
    blocks.append({'content': {'attachment_block': {'attachments': [{'url': 'https://example.com/file'}]}}})
    with pytest.raises(ValueError, match='云端附件'):
        copy_attachments(parse_snapshot(data), root)
    blocks[-1] = {'content': {'future_media_block': {}}}
    with pytest.raises(ValueError, match='内容类型尚未适配'):
        copy_attachments(parse_snapshot(data), root)


def test_native_session_uses_fixed_read_routes_and_full_body_request():
    socket = FakeSocket({'id': 1, 'result': {'result': {'value': {'code': 0, 'data': {}}}}})
    app = DoubaoWorkSession(socket)
    assert app.get('messages', identity='123', cursor='10') == {}
    expression = socket.sent[0]['params']['expression']
    assert '/im/chain/single' in expression and 'lazy_load_strategy' not in expression
    for operation, parameters in [('delete', {}), ('info', {'identity': '123', 'url': 'x'}),
                                  ('messages', {'identity': '123', 'cursor': '9007199254740992'})]:
        with pytest.raises(ValueError):
            app.get(operation, **parameters)
    assert len(socket.sent) == 1


def test_target_must_be_unique_main_app_and_loopback():
    class Transport:
        def __init__(self, rows):
            self.rows = rows

        def request(self, **kwargs):
            assert kwargs['trust_env'] is False and kwargs['follow_redirects'] is False
            return CurlResponse(body=json.dumps(self.rows), status_code=200, headers={})
    target = {'type': 'page', 'url': 'doubaowork://doubaowork-chat/chat',
              'webSocketDebuggerUrl': 'ws://127.0.0.1:9227/devtools/page/main'}
    assert native_target(Transport([target])) == target['webSocketDebuggerUrl']
    for rows in ([target, target], [{**target, 'url': 'doubaowork://doubaowork-launcher/chat'}],
                 [{**target, 'webSocketDebuggerUrl': 'ws://192.0.2.1:9227/devtools/page/main'}]):
        with pytest.raises(ValueError):
            native_target(Transport(rows))
