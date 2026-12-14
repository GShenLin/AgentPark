"""Read-only access to the installed DoubaoWork App's authenticated IM SDK."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from urllib.parse import urlparse
from uuid import uuid4

from websockets.sync.client import connect
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlTransportError
from .native_protocol import NativeReadSession

PORT = 9227
SUPPORTED_VERSION = '2.35.19'


def installed_version() -> str:
    manifest = Path(os.environ.get('LOCALAPPDATA', '')) / 'DoubaoWork/Application/app/manifest.json'
    if not manifest.is_file():
        raise ValueError('未找到 DouBaoWork Windows App')
    data = json.loads(manifest.read_text(encoding='utf-8'))
    if data.get('productName') != 'DoubaoWork' or data.get('version') != SUPPORTED_VERSION:
        raise ValueError('此 DouBaoWork 版本的会话接口尚未验证，需要更新适配器')
    return data['version']


def native_target(transport=None) -> str:
    response = (transport or CurlHttpTransport()).request(
        url=f'http://127.0.0.1:{PORT}/json/list', timeout_sec=2, connect_timeout=1,
        follow_redirects=False, trust_env=False, max_response_bytes=1024 * 1024)
    response.raise_for_status()
    targets = response.json()
    if not isinstance(targets, list):
        raise ValueError('Invalid DouBaoWork native target list')
    matches = []
    for item in targets:
        if not isinstance(item, dict) or item.get('type') != 'page':
            continue
        location = urlparse(item.get('url', ''))
        if (location.scheme, location.hostname, location.path) != ('doubaowork', 'doubaowork-chat', '/chat'):
            continue
        address = item.get('webSocketDebuggerUrl')
        if not isinstance(address, str):
            raise ValueError('DouBaoWork 未提供会话窗口连接')
        parsed = urlparse(address)
        if (parsed.scheme != 'ws' or parsed.hostname != '127.0.0.1' or parsed.port != PORT
                or parsed.username or parsed.password or not parsed.path.startswith('/devtools/page/')):
            raise ValueError('DouBaoWork 连接必须保持在本机指定端口')
        matches.append(address)
    if len(matches) != 1:
        raise ValueError('请保持一个 DouBaoWork 主会话窗口打开')
    return matches[0]


def connection_status() -> dict:
    try:
        installed_version()
        native_target()
    except CurlTransportError:
        return {'available': False, 'reason': 'doubaowork_connection_required'}
    except (ValueError, OSError) as exc:
        return {'available': False, 'reason': 'doubaowork_connection_error', 'detail': str(exc)}
    return {'available': True}


class DoubaoWorkSession(NativeReadSession):
    def __init__(self, socket):
        super().__init__(socket, 'DouBaoWork')

    def get(self, operation: str, **parameters) -> dict:
        if operation == 'list':
            if (set(parameters) != {'cursor', 'pin', 'archived'} or type(parameters['archived']) is not bool
                    or type(parameters['pin']) is not int or parameters['pin'] not in (0, 1)):
                raise ValueError('Invalid DouBaoWork list parameters')
            cursor = decimal(parameters['cursor'], 'cursor', allow_zero=True)
            if int(cursor) > 2**53 - 1:
                raise ValueError('DouBaoWork cursor exceeds exact numeric range')
            module, export, route = 'qpc', 'K', '/im/chain/recent_conv'
            body = {'conv_version': int(cursor), 'api_version': 1, 'direction': 3 if cursor == '0' else 1,
                    'limit': 50, 'message_count_per_conv': 0,
                    'option': {'not_need_message': True, 'need_complete_conversation': True,
                               'need_pc_pin_chain': not parameters['archived'], 'pc_pin_query_type': parameters['pin'],
                               'need_coco_conversation': cursor == '0' and not parameters['archived'],
                               'need_coco_bot': cursor == '0' and not parameters['archived'],
                               'exclude_archive': not parameters['archived'], 'only_archive': parameters['archived']}}
        elif operation in ('info', 'messages'):
            identity = decimal(parameters.get('identity'), 'conversation id')
            if operation == 'info':
                if set(parameters) != {'identity'}:
                    raise ValueError('Invalid DouBaoWork info parameters')
                module, export, route = 'ESF', 'G', '/im/conversation/info'
                body = {'conversation_id': identity, 'conversation_type': 3, 'bot_id': '', 'ext': {},
                        'option': {'need_bot_info': True}}
            else:
                if set(parameters) != {'identity', 'cursor'}:
                    raise ValueError('Invalid DouBaoWork message parameters')
                cursor = decimal(parameters['cursor'], 'cursor')
                if int(cursor) > 2**53 - 1:
                    raise ValueError('DouBaoWork cursor exceeds exact numeric range')
                module, export, route = 'fw1', '$', '/im/chain/single'
                body = {'conversation_id': identity, 'conversation_type': 3, 'anchor_index': int(cursor),
                        'direction': 1, 'limit': 50, 'filter': {'index_list': []}, 'ext': {},
                        'evaluate_ab_params': '', 'evaluate_common_params': ''}
                # Omit lazy_load_strategy: request full message bodies, not UI placeholders.
        else:
            raise ValueError('Unsupported DouBaoWork read operation')
        expression = '''(async () => {
          const chunks = window['chunk_@flow-web/desktop'];
          if (!Array.isArray(chunks)) throw new Error('Unsupported DouBaoWork runtime');
          let request;
          chunks.push([[%s], {}, r => {request = r}]);
          if (!request?.m?.[%s] || !String(request.m[%s]).includes(%s))
            throw new Error('DouBaoWork read interface changed');
          const read = request(%s)[%s];
          if (typeof read !== 'function') throw new Error('Unsupported DouBaoWork read interface');
          return await read(%s);
        })()''' % tuple(json.dumps(value) for value in (
            'agentpark-read-' + uuid4().hex, module, module, route, module, export, body))
        result = self._evaluate(expression)
        if type(result.get('code')) is not int or result['code'] != 0:
            raise RuntimeError('DouBaoWork 会话读取失败：' + str(result.get('msg', 'invalid response'))[:300])
        if not isinstance(result.get('data'), dict):
            raise ValueError('DouBaoWork 没有返回完整来源数据')
        return result['data']


def decimal(value, name, *, allow_zero=False) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,19}', value) or (not allow_zero and value == '0'):
        raise ValueError('Invalid DouBaoWork ' + name)
    return value


@contextmanager
def open_app_session():
    installed_version()
    with connect(native_target(), open_timeout=5, close_timeout=2, max_size=40*1024*1024, proxy=None) as socket:
        yield DoubaoWorkSession(socket)
