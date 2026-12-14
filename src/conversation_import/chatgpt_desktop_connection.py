"""Read-only connection to the native ChatGPT renderer's own request SDK.

The user starts ChatGPT with the supplied local-connection launcher. No App
credentials are extracted, and the bridge has no generic script/URL API.
"""
from contextlib import contextmanager
import json
import base64
from pathlib import Path
import re
import struct
import subprocess
from urllib.parse import parse_qs, urlparse

from websockets.sync.client import connect

from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlTransportError
from .native_protocol import NativeReadSession

PORT = 9226
ENDPOINT = f'http://127.0.0.1:{PORT}'
MAX_FRAME = 96 * 1024 * 1024


def request_module(archive: Path) -> str:
    """Resolve the App-owned public SDK module from its ASAR directory."""
    with archive.open('rb') as stream:
        header = stream.read(16)
        if len(header) != 16:
            raise ValueError('ChatGPT App archive header is incomplete')
        size = struct.unpack('<I', header[12:16])[0]
        if not 0 < size <= 16 * 1024 * 1024:
            raise ValueError('Unsupported ChatGPT App archive header')
        directory = json.loads(stream.read(size))
    try:
        assets = directory['files']['webview']['files']['assets']['files']
    except (KeyError, TypeError) as exc:
        raise ValueError('This ChatGPT App version has no supported native request module') from exc
    names = [name for name in assets if re.fullmatch(r'chatgpt-request-[a-f0-9]+\.js', name)]
    if len(names) != 1:
        raise ValueError('This ChatGPT App version has no unique native request module')
    return names[0]


def installed_archive() -> Path:
    # Query the current user's registered Windows package, never search credentials.
    result = subprocess.run([
        'powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
        'Get-AppxPackage -Name OpenAI.Codex | Select-Object -ExpandProperty InstallLocation',
    ], capture_output=True, text=True, timeout=10,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    paths = result.stdout.strip().splitlines()
    if result.returncode != 0 or len(paths) != 1:
        raise ValueError('未找到支持此连接方式的 ChatGPT Windows App')
    archive = Path(paths[0]) / 'app' / 'resources' / 'app.asar'
    if not archive.is_file():
        raise ValueError('ChatGPT App 安装不完整，未找到原生会话接口')
    return archive


def native_target(transport=None) -> str:
    transport = transport or CurlHttpTransport()
    response = transport.request(url=ENDPOINT + '/json/list', timeout_sec=2, connect_timeout=1,
                                 follow_redirects=False, trust_env=False, max_response_bytes=1024 * 1024)
    response.raise_for_status()
    targets = response.json()
    if not isinstance(targets, list):
        raise ValueError('ChatGPT App connection returned an invalid target list')
    matches = []
    for target in targets:
        if not isinstance(target, dict) or target.get('type') != 'page':
            continue
        location = urlparse(target.get('url', ''))
        query = parse_qs(location.query)
        if (location.scheme == 'app' and location.hostname == '-' and location.path == '/index.html'
                and 'initialRoute' not in query and query.get('window') != ['page']):
            socket = target.get('webSocketDebuggerUrl')
            if not isinstance(socket, str):
                raise ValueError('ChatGPT App connection did not provide a native page socket')
            address = urlparse(socket)
            if (address.scheme != 'ws' or address.hostname != '127.0.0.1' or address.port != PORT
                    or address.username or address.password or not address.path.startswith('/devtools/page/')):
                raise ValueError('ChatGPT App connection must stay on its configured local endpoint')
            matches.append(socket)
    if len(matches) != 1:
        raise ValueError('未找到唯一的 ChatGPT App 主窗口；请保持一个主窗口打开')
    return matches[0]


def connection_status() -> dict:
    try:
        native_target()
    except CurlTransportError as exc:
        return {'available': False, 'reason': 'chatgpt_connection_required', 'detail': str(exc)}
    except (ValueError, OSError) as exc:
        return {'available': False, 'reason': 'chatgpt_connection_error', 'detail': str(exc)}
    return {'available': True}


class ChatGptAppSession(NativeReadSession):
    def __init__(self, socket, module: str):
        super().__init__(socket, "ChatGPT App")
        self.module = module

    def get(self, operation: str, **parameters) -> dict:
        if operation in ('read', 'file', 'sandbox'):
            identity = parameters.get('identity')
            if not isinstance(identity, str) or not re.fullmatch(r'[a-fA-F0-9-]{36}', identity):
                raise ValueError('Invalid ChatGPT conversation identifier')
        if operation == 'list':
            if set(parameters) != {'offset', 'archived'} or type(parameters['offset']) is not int or parameters['offset'] < 0 or type(parameters['archived']) is not bool:
                raise ValueError('Invalid ChatGPT list request')
            route = '/conversations'
            options = {'parameters': {'query': {'offset': parameters['offset'], 'limit': 100,
                       'order': 'updated', 'is_archived': parameters['archived']}}}
        elif operation == 'read':
            identity = parameters.get('identity')
            if set(parameters) != {'identity'} or not isinstance(identity, str) or not re.fullmatch(r'[a-fA-F0-9-]{36}', identity):
                raise ValueError('Invalid ChatGPT conversation identifier')
            route = '/conversation/{conversation_id}'
            options = {'parameters': {'path': {'conversation_id': identity}}}
        elif operation == 'file':
            file_id = parameters.get('file_id')
            if set(parameters) != {'identity', 'file_id'} or not isinstance(file_id, str) or not re.fullmatch(r'[a-zA-Z0-9_#.*-]{1,250}', file_id):
                raise ValueError('Invalid ChatGPT file identifier')
            route = '/files/download/{file_id}'
            options = {'parameters': {'path': {'file_id': file_id.replace('#', '*')},
                       'query': {'conversation_id': identity, 'download_intent': True}}}
        elif operation == 'sandbox':
            path, message = parameters.get('path'), parameters.get('message_id')
            if (set(parameters) != {'identity', 'path', 'message_id'} or not isinstance(path, str)
                    or not path.startswith('/mnt/data/') or '..' in path.split('/')
                    or not isinstance(message, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', message)):
                raise ValueError('Invalid ChatGPT sandbox attachment reference')
            route = '/conversation/{conversation_id}/interpreter/download'
            options = {'parameters': {'path': {'conversation_id': identity}, 'query': {
                'message_id': message, 'sandbox_path': path, 'download_intent': True}}}
        else:
            raise ValueError('Unsupported ChatGPT read operation')
        # The installed App's SDK supplies its own authenticated transport. Neither
        # session tokens nor cookie APIs are exposed to AgentPark.
        expression = '''(async () => {
          const sdk = await import(new URL(%s, location.href).href);
          if (!sdk.Request || typeof sdk.Request.safeGet !== 'function')
            throw new Error('Unsupported ChatGPT native request SDK');
          return await sdk.Request.safeGet(%s, %s);
        })()''' % (json.dumps('/assets/' + self.module), json.dumps(route), json.dumps(options))
        return self._evaluate(expression)

    def download_content(self, url: str) -> tuple[bytes, str]:
        """Use App-owned authentication for its protected binary content route."""
        address = urlparse(url)
        if (address.scheme != 'https' or address.hostname != 'chatgpt.com'
                or address.port not in (None, 443) or address.username or address.password
                or address.path != '/backend-api/estuary/content' or address.fragment):
            raise ValueError('Unsupported authenticated ChatGPT attachment route')
        expression = '''(async () => {
          const sdk = await import(new URL(%s, location.href).href);
          const response = await sdk.Request.getResponse(%s);
          if (!response.ok) throw new Error('Attachment download HTTP ' + response.status);
          const reader = response.body.getReader(), chunks = [];
          let size = 0;
          try {
            while (true) {
              const {done, value} = await reader.read();
              if (done) break;
              size += value.byteLength;
              if (size > 67108864) throw new Error('Attachment exceeds 64 MiB');
              chunks.push(value);
            }
          } finally { await reader.cancel(); reader.releaseLock(); }
          const mime = response.headers.get('content-type') || 'application/octet-stream';
          const blob = new Blob(chunks, {type: mime});
          const data = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result.split(',')[1]);
            reader.onerror = () => reject(reader.error);
            reader.readAsDataURL(blob);
          });
          return {data, mime, size};
        })()''' % (json.dumps('/assets/' + self.module), json.dumps(url))
        result = self._evaluate(expression)
        if (not isinstance(result.get('data'), str) or not isinstance(result.get('mime'), str)
                or type(result.get('size')) is not int or not 0 <= result['size'] <= 64 * 1024 * 1024):
            raise ValueError('Invalid ChatGPT attachment response')
        data = base64.b64decode(result['data'], validate=True)
        if len(data) != result['size']:
            raise ValueError('Incomplete ChatGPT attachment response')
        return data, result['mime'].split(';', 1)[0]


@contextmanager
def open_app_session():
    address = native_target()
    module = request_module(installed_archive())
    with connect(address, open_timeout=5, close_timeout=2, max_size=MAX_FRAME, proxy=None) as socket:
        yield ChatGptAppSession(socket, module)
