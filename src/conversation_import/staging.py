"""Bounded, expiring previews; commits import exactly the reviewed snapshot."""
import threading
import time
import uuid
from dataclasses import dataclass

from .contracts import Conversation, MAX_IMPORT_BYTES
from .attachments import MAX_SELECTION_BYTES, require_complete
from src.memory_contracts import encode


@dataclass(frozen=True)
class Preview:
    target: tuple[str, str, str]
    conversations: tuple[Conversation, ...]
    created_at: float
    size: int


class PreviewStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries: dict[str, Preview] = {}

    def _expire(self):
        now = time.monotonic()
        self.entries = {key: entry for key, entry in self.entries.items() if now - entry.created_at < 600}

    def put(self, target: tuple[str, str, str], conversations: list[Conversation]) -> str:
        for conversation in conversations:
            require_complete(conversation)
        size = sum(len(encode(item.raw).encode('utf-8')) for item in conversations)
        if size > MAX_IMPORT_BYTES:
            raise ValueError('Selection exceeds 32 MiB; import fewer conversations')
        size += sum(len(asset.data) for item in conversations for asset in item.attachments)
        if size > MAX_SELECTION_BYTES:
            raise ValueError('所选会话及附件超过 128 MiB，请减少选择；未执行部分导入')
        with self.lock:
            self._expire()
            if len(self.entries) >= 10 or sum(entry.size for entry in self.entries.values()) + size > 128 * 1024 * 1024:
                raise RuntimeError('Too many pending previews; close an earlier preview or wait ten minutes')
            key = uuid.uuid4().hex
            self.entries[key] = Preview(target, tuple(conversations), time.monotonic(), size)
            return key

    def get(self, key: str, target: tuple[str, str, str]) -> Preview:
        with self.lock:
            self._expire()
            entry = self.entries.get(key)
            if entry is None:
                raise ValueError('Preview expired or server restarted; prepare the import again')
            if entry.target != target:
                raise ValueError('Target node changed or its memory was cleared; prepare the import again')
            return entry

    def discard(self, key: str):
        with self.lock:
            self.entries.pop(key, None)
