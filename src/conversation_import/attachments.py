"""Explicit attachment contracts and bounded, immutable binary snapshots."""
import base64
from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import re
from urllib.parse import unquote, urlparse

from src.memory_contracts import digest

MAX_ATTACHMENT_BYTES = 64 * 1024 * 1024
MAX_SELECTION_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class AttachmentRef:
    reference: str
    name: str
    mime: str = 'application/octet-stream'
    message_id: str = ''

    def __post_init__(self):
        if any(not isinstance(value, str) or not value for value in (self.reference, self.name, self.mime)):
            raise ValueError('附件引用、名称和类型必须是非空字符串')


@dataclass(frozen=True)
class Attachment:
    reference: str
    name: str
    mime: str
    data: bytes

    def __post_init__(self):
        if any(not isinstance(value, str) or not value for value in (self.reference, self.name, self.mime)) or not isinstance(self.data, bytes):
            raise ValueError('Attachment requires a reference, name and original binary bytes')
        if len(self.data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f'附件超过 64 MiB，未截断：{self.name}')

    @property
    def sha256(self):
        return hashlib.sha256(self.data).hexdigest()

    def metadata(self):
        return {'reference': self.reference, 'name': self.name, 'mime': self.mime,
                'sha256': self.sha256, 'size': len(self.data)}


def attach(conversation, attachments):
    assets = tuple(attachments)
    expected = {ref.reference for ref in conversation.attachment_refs}
    actual = {asset.reference for asset in assets}
    if expected != actual or len(actual) != len(assets):
        raise ValueError('附件未完整复制，已停止导入：' + ', '.join(sorted(expected - actual))[:300])
    if sum(len(asset.data) for asset in assets) > MAX_SELECTION_BYTES:
        raise ValueError('会话附件合计超过 128 MiB，未执行部分导入')
    if not assets:
        return conversation
    fingerprint = digest({'original': conversation.raw, 'attachments': [asset.metadata() for asset in assets]})
    return replace(conversation, attachments=assets, fingerprint=fingerprint,
                   source_id=digest([conversation.provider, conversation.conversation_id, fingerprint]))


def require_complete(conversation):
    if {r.reference for r in conversation.attachment_refs} != {a.reference for a in conversation.attachments}:
        raise ValueError('来源中有尚未取得的附件文件，请使用已连接的 App 或包含附件的来源；不能仅导入引用')


def inline_attachment(ref: AttachmentRef) -> Attachment:
    match = re.fullmatch(r'data:([^;,]+);base64,(.*)', ref.reference, re.DOTALL)
    if not match:
        raise ValueError('Unsupported embedded attachment encoding')
    if len(match[2]) > MAX_ATTACHMENT_BYTES * 4 // 3 + 4:
        raise ValueError('Embedded attachment exceeds 64 MiB')
    return Attachment(ref.reference, ref.name, match[1], base64.b64decode(match[2], validate=True))


def local_attachment(ref: AttachmentRef, root: Path) -> Attachment:
    if ref.reference.startswith('data:'):
        return inline_attachment(ref)
    uri = urlparse(ref.reference)
    if uri.scheme == 'file':
        if uri.netloc:
            raise ValueError('不读取网络文件共享附件')
        name = unquote(uri.path)
        if len(name) > 2 and name[0] == '/' and name[2] == ':':
            name = name[1:]
    else:
        name = ref.reference
    path = Path(name)
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(f'附件不在来源文件目录内或已经丢失：{ref.name}')
    before = path.stat()
    if before.st_size > MAX_ATTACHMENT_BYTES:
        raise ValueError(f'附件超过 64 MiB：{ref.name}')
    data = path.read_bytes()
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError('附件在读取期间变化，请重试')
    return Attachment(ref.reference, ref.name, ref.mime, data)


def capture_declared(conversation, root: Path | None = None, inherited=()):
    from .attachment_refs import declared_references, chatgpt_references
    refs = {ref.reference: ref for ref in declared_references(conversation.raw)}
    for original in conversation.raw.get('imported_sources', []):
        if isinstance(original, dict) and 'mapping' in original:
            refs.update({ref.reference: ref for ref in chatgpt_references(original)})
    assets = {}
    for asset in inherited:
        if asset.reference in assets and assets[asset.reference].sha256 != asset.sha256:
            raise ValueError('不同来源的同名附件引用内容冲突，请分别导入来源会话')
        assets[asset.reference] = asset
        refs.setdefault(asset.reference, AttachmentRef(asset.reference, asset.name, asset.mime))
    total = sum(len(asset.data) for asset in assets.values())
    for ref in refs.values():
        if ref.reference in assets:
            continue
        if root is None and not ref.reference.startswith('data:'):
            continue  # Explicitly unresolved: preview/commit rejects references without bytes.
        asset = local_attachment(ref, root) if root is not None else inline_attachment(ref)
        assets[ref.reference] = asset
        total += len(asset.data)
        if total > MAX_SELECTION_BYTES:
            raise ValueError('会话附件合计超过 128 MiB，未执行部分导入')
    item = replace(conversation, attachment_refs=tuple(refs.values()), attachments=tuple(assets.values()))
    return attach(item, assets.values()) if len(refs) == len(assets) else item
