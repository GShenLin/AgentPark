"""Provider-neutral contract: immutable source, complete records, explicit coverage."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from src.memory_contracts import digest, encode
from .attachments import Attachment, AttachmentRef

MAX_IMPORT_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class Conversation:
    provider: str
    source_id: str
    conversation_id: str
    title: str
    fingerprint: str
    raw: dict
    records: tuple[dict, ...]
    branches: int
    non_text_messages: int
    scope: str
    excluded_records: int = 0
    attachment_refs: tuple[AttachmentRef, ...] = ()
    attachments: tuple[Attachment, ...] = ()

    def preview(self) -> dict:
        return {"provider": self.provider, "source_id": self.source_id,
                "conversation_id": self.conversation_id, "title": self.title,
                "fingerprint": self.fingerprint, "message_count": len(self.records),
                "branch_count": self.branches, "non_text_messages": self.non_text_messages,
                "scope": self.scope, "assets_included": len(self.attachments) == len(self.attachment_refs),
                "attachment_count": len(self.attachments), "attachment_bytes": sum(len(a.data) for a in self.attachments),
                "excluded_records": self.excluded_records}


def snapshot(provider: str, identity: str, title: str, raw: dict, records: list[dict], *,
             branches: int = 1, non_text: int = 0, scope: str, excluded_records: int = 0) -> Conversation:
    if not identity or not title or not records:
        raise ValueError("Conversation requires identity, title and original records")
    if len(encode(raw).encode('utf-8')) > MAX_IMPORT_BYTES:
        raise ValueError('Conversation exceeds the 32 MiB import limit; no content was truncated')
    fingerprint = digest(raw)
    return Conversation(provider, digest([provider, identity, fingerprint]), identity, title,
                        fingerprint, raw, tuple(records), branches, non_text, scope, excluded_records)


class ConversationSource(Protocol):
    """Source adapters return originals, never model summaries or partial page text."""
    def list_conversations(self) -> list[dict]: ...
    def read(self, identity: str) -> Conversation: ...
