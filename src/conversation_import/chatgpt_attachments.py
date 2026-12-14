"""Retrieve declared ChatGPT binary originals through its native file API."""
from urllib.parse import unquote, urljoin, urlparse

from src.providers.curl_transport import CurlHttpTransport
from .attachments import Attachment, MAX_ATTACHMENT_BYTES, inline_attachment


def validate_download_url(url: str):
    if not isinstance(url, str):
        raise ValueError('ChatGPT 未返回附件下载地址')
    parsed = urlparse(url)
    host = parsed.hostname or ''
    allowed = (host == 'chatgpt.com' or host.endswith('.oaiusercontent.com')
               or host.endswith('.blob.core.windows.net'))
    if parsed.scheme != 'https' or not allowed or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ValueError('ChatGPT 附件返回了不支持的下载来源，已停止下载')


def download_attachment(app, conversation_id, ref, transport=None):
    if ref.reference.startswith('data:'):
        return inline_attachment(ref)
    if ref.reference.startswith(('file-service://', 'sediment://')):
        file_id = ref.reference.split('://', 1)[1]
        result = app.get('file', identity=conversation_id, file_id=file_id)
    elif ref.reference.startswith('sandbox:'):
        result = app.get('sandbox', identity=conversation_id, message_id=ref.message_id,
                         path=unquote(ref.reference.removeprefix('sandbox:')))
    elif ref.reference.startswith('https://'):
        result = {'download_url': ref.reference}
    else:
        raise ValueError('不支持的 ChatGPT 附件引用，未执行部分导入：' + ref.name)
    if result.get('status') not in (None, 'success') or not isinstance(result.get('download_url'), str):
        raise ValueError('ChatGPT 附件已经失效或无权下载：' + ref.name)
    url = result['download_url']
    validate_download_url(url)
    if urlparse(url).hostname == 'chatgpt.com':
        data, mime = app.download_content(url)
        return Attachment(ref.reference, ref.name, mime, data)
    transport = transport or CurlHttpTransport()
    for _ in range(5):
        validate_download_url(url)
        response = transport.request(url=url, follow_redirects=False, max_response_bytes=MAX_ATTACHMENT_BYTES,
                                     timeout_sec=60, connect_timeout=15)
        if response.status_code in (301, 302, 303, 307, 308):
            location = next((value for key, value in response.headers.items() if key.lower() == 'location'), None)
            if not location:
                raise ValueError('附件下载重定向缺少地址：' + ref.name)
            url = urljoin(url, location)
            continue
        if response.status_code != 200:
            raise ValueError(f'附件下载失败（HTTP {response.status_code}）：{ref.name}')
        mime = next((value.split(';', 1)[0] for key, value in response.headers.items() if key.lower() == 'content-type'), ref.mime)
        return Attachment(ref.reference, ref.name, mime, response.content)
    raise ValueError('附件下载重定向次数超限：' + ref.name)
