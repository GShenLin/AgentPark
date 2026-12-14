from contextlib import contextmanager
import json
from pathlib import Path
import struct

import pytest

from src.conversation_import.chatgpt_desktop import ChatGptDesktopSource
from src.conversation_import.chatgpt_desktop_connection import ChatGptAppSession, native_target, request_module
from src.providers.curl_types import CurlResponse
from tests.test_conversation_import import conversation


IDENTITY = '6ae6d609-dc2c-83e8-8663-2fe58ebd6bde'


def source_for(app):
    @contextmanager
    def session():
        yield app
    return ChatGptDesktopSource(session)


class FakeApp:
    def __init__(self, replies):
        self.replies, self.calls = iter(replies), []

    def get(self, operation, **parameters):
        self.calls.append((operation, parameters))
        return next(self.replies)


def test_all_list_pages_and_archives_are_read():
    app = FakeApp([
        {'items': [{'id': 'a', 'title': 'first'}], 'total': 2},
        {'items': [{'id': 'b', 'title': 'second'}], 'total': 2},
        {'items': [{'id': 'c', 'title': 'archived'}], 'total': 1},
    ])
    rows = source_for(app).list_conversations()
    assert [row['id'] for row in rows] == ['a', 'b', 'c']
    assert rows[-1]['archived'] is True
    assert app.calls == [('list', {'offset': 0, 'archived': False}),
                         ('list', {'offset': 1, 'archived': False}),
                         ('list', {'offset': 0, 'archived': True})]


def test_native_total_is_a_growing_lower_bound_until_last_page():
    app = FakeApp([
        {'items': [{'id': 'a', 'title': 'first'}], 'total': 2},
        {'items': [{'id': 'b', 'title': 'second'}], 'total': 3},
        {'items': [{'id': 'c', 'title': 'third'}], 'total': 3},
        {'items': [], 'total': 0},
    ])
    assert len(source_for(app).list_conversations()) == 3


def test_protected_binary_uses_app_sdk_and_validates_size_and_route():
    socket = FakeSocket({'id': 1, 'result': {'result': {'value': {
        'data': 'AP8=', 'mime': 'image/png', 'size': 2}}}})
    app = ChatGptAppSession(socket, 'chatgpt-request-1234.js')
    assert app.download_content('https://chatgpt.com/backend-api/estuary/content?id=file') == (b'\x00\xff', 'image/png')
    assert 'sdk.Request.getResponse' in socket.sent[0]['params']['expression']
    for url in ('https://chatgpt.com/backend-api/accounts', 'https://evil.invalid/backend-api/estuary/content',
                'http://127.0.0.1/backend-api/estuary/content'):
        with pytest.raises(ValueError, match='route'):
            app.download_content(url)
    socket = FakeSocket({'id': 1, 'result': {'result': {'value': {
        'data': 'AP8=', 'mime': 'image/png', 'size': 3}}}})
    with pytest.raises(ValueError, match='Incomplete'):
        ChatGptAppSession(socket, 'chatgpt-request-1234.js').download_content(
            'https://chatgpt.com/backend-api/estuary/content?id=file')


@pytest.mark.parametrize('pages', [
    [{'items': [], 'total': 2}],
    [{'items': [{'id': 'a', 'title': 'first'}], 'total': 2}, {'items': [], 'total': 1}],
    [{'items': [{'id': 'a', 'title': 'first'}], 'total': 2},
     {'items': [{'id': 'a', 'title': 'first'}], 'total': 2}],
    [{'items': [], 'total': None}],
])
def test_incomplete_or_moving_list_is_not_returned(pages):
    with pytest.raises((ValueError, RuntimeError)):
        source_for(FakeApp(pages)).list_conversations()


def test_native_mapping_retains_all_branches_and_untruncated_long_messages():
    raw = conversation()
    raw['id'] = IDENTITY
    for node in raw['mapping'].values():
        if node['message'] is not None:
            node['message']['content']['parts'] = ['原文' * 20000]
    item = source_for(FakeApp([raw])).read(IDENTITY)
    assert item.raw == raw
    assert item.branches == 2
    assert item.scope == 'native_chatgpt_full_mapping_all_branches'
    assert all(len(row['message']['content']['parts'][0]) == 40000 for row in item.records)
    with pytest.raises(ValueError, match='另一条'):
        source_for(FakeApp([raw])).read('another-id')
    raw['page_info'] = {'has_previous_page': True, 'has_next_page': False}
    with pytest.raises(ValueError, match='paginated'):
        source_for(FakeApp([raw])).read(IDENTITY)


class FakeSocket:
    def __init__(self, response):
        self.response, self.sent = response, []

    def send(self, message):
        self.sent.append(json.loads(message))

    def recv(self, **kwargs):
        return json.dumps(self.response)


def test_bridge_uses_only_app_sdk_and_fixed_read_operations():
    socket = FakeSocket({'id': 1, 'result': {'result': {'value': {'mapping': {}}}}})
    app = ChatGptAppSession(socket, 'chatgpt-request-1234.js')
    assert app.get('read', identity=IDENTITY) == {'mapping': {}}
    expression = socket.sent[0]['params']['expression']
    assert 'sdk.Request.safeGet' in expression
    assert '/conversation/{conversation_id}' in expression
    assert 'document.cookie' not in expression and 'fetch(' not in expression
    assert '/assets/chatgpt-request-1234.js' in expression
    for operation, values in [('delete', {'identity': IDENTITY}), ('read', {'identity': "'); alert(1)//"}),
                              ('list', {'offset': -1, 'archived': False})]:
        with pytest.raises(ValueError):
            app.get(operation, **values)
    assert len(socket.sent) == 1


def test_bridge_does_not_mask_app_errors_or_truncated_remote_objects():
    for response in [
        {'id': 1, 'error': {'message': 'rejected'}},
        {'id': 1, 'result': {'exceptionDetails': {'text': 'Unauthorized'}}},
        {'id': 1, 'result': {'result': {'objectId': 'remote-only'}}},
    ]:
        with pytest.raises((ValueError, RuntimeError)):
            ChatGptAppSession(FakeSocket(response), 'chatgpt-request-1234.js').get('read', identity=IDENTITY)


def test_native_endpoint_rejects_remote_targets_and_ambiguous_app_windows():
    class Transport:
        def __init__(self, targets):
            self.targets = targets

        def request(self, **kwargs):
            assert kwargs['url'] == 'http://127.0.0.1:9226/json/list'
            assert kwargs['follow_redirects'] is False and kwargs['trust_env'] is False
            return CurlResponse(json.dumps(self.targets), 200)

    target = {'type': 'page', 'url': 'app://-/index.html',
              'webSocketDebuggerUrl': 'ws://127.0.0.1:9226/devtools/page/native'}
    assert native_target(Transport([target])).endswith('/native')
    auxiliary = [{**target, 'url': url} for url in (
        'app://-/index.html?initialRoute=%2Favatar-overlay',
        'app://-/detached-window.html?initialRoute=%2Fdetached-window',
        'app://-/index.html?window=page')]
    assert native_target(Transport([*auxiliary, target])).endswith('/native')
    for targets in [[target, target], [{**target, 'webSocketDebuggerUrl': 'ws://example.com:9226/devtools/page/native'}],
                    [{**target, 'url': 'https://chatgpt.com/'}]]:
        with pytest.raises(ValueError):
            native_target(Transport(targets))


def test_archive_module_resolution_is_structured_and_unique(tmp_path: Path):
    path = tmp_path / 'app.asar'
    entries = {'chatgpt-request-123abc.js': {'size': 1, 'offset': '0'}}
    def save():
        data = json.dumps({'files': {'webview': {'files': {'assets': {'files': entries}}}}}).encode()
        path.write_bytes(struct.pack('<IIII', 4, len(data) + 8, len(data) + 4, len(data)) + data)
    save()
    assert request_module(path) == 'chatgpt-request-123abc.js'
    entries['chatgpt-request-456def.js'] = {}
    save()
    with pytest.raises(ValueError, match='unique'):
        request_module(path)
