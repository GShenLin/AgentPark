"""Create a resumable node session from an imported external conversation."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import inspect
import json
from pathlib import Path
import re
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.conversation_context.checkpoint import encode as encode_checkpoint_record, estimate_tokens, save_checkpoint
from src.conversation_context.window import CHECKPOINT_PREFIX
from src.long_term_memory.store import MemoryStore
from src.node_storage.memory.writer import replace_node_memory_records
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_records import build_node_memory_record
from src.node_storage.node_memory_store import load_recent_node_memory_records
from src.node_storage.node_memory_transaction import run_memory_transaction
from src.node_storage.node_session_store import (
    DEFAULT_SESSION_ID, SESSION_NODE_TYPES, create_session, session_directory, write_session,
)
from src.node_storage.secure_fs import ensure_private_dir
from src.web_backend.request_access import has_owner_access
from .store import ImportedConversations

_COMPACTION_TYPES = frozenset({
    "compaction", "compaction_summary", "compact_boundary", "conversation_checkpoint", "summary",
})
_SESSION_HEX_RE = re.compile(r"^[a-f0-9]{32}$")
_SUMMARY_MAX_TOKENS = 1800
_SUMMARY_EXCERPT_CHARS = 320


class ImportedConversationNotFoundError(KeyError): pass
class SessionAlreadyExistsError(FileExistsError): pass

def project_checkpoint_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build canonical checkpoint records matching nodes/agent_history.py fingerprints."""
    return [
        {
            "id": entry["id"],
            "record": encode_checkpoint_record({
                "role": entry["role"], "parts": entry.get("parts", []), "trace_id": entry.get("trace_id"),
            }),
        }
        for entry in records
        if entry.get("role") in {"user", "assistant", "voice"} and entry.get("context_policy") != "exclude"
    ]


@dataclass(frozen=True)
class ImportedSessionResumeResult:
    session_id: str
    session_dir: str
    title: str
    import_id: str
    provider: str
    conversation_id: str
    imported_message_count: int
    compacted_until_id: str
    summary: str
    summary_source: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_role(raw_role: object) -> str:
    role = str(raw_role or "").strip().lower()
    if role in {"user", "human"}:
        return "user"
    if role == "system":
        return "system"
    return "assistant"


def _collect_text_items(items: list[Any]) -> str:
    chunks: list[str] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            chunks.append(item.strip())
        elif isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            chunks.append(item["text"].strip())
    return "\n".join(chunks)


def _extract_message_text(record: dict[str, Any]) -> str:
    payload = record.get("message")
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return ""
    content = payload.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, dict):
        if isinstance(content.get("parts"), list) and (joined := _collect_text_items(content["parts"])):
            return joined
        if isinstance(content.get("text"), str) and content["text"].strip():
            return content["text"].strip()
    if isinstance(content, list) and (joined := _collect_text_items(content)):
        return joined
    for key in ("text", "summary", "body"):
        if isinstance(payload.get(key), str) and payload[key].strip():
            return payload[key].strip()
    if isinstance(payload.get("parts"), list) and (joined := _collect_text_items(payload["parts"])):
        return joined
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _extract_created_at(record: dict[str, Any], fallback_ts: float) -> str:
    payload = record.get("message")
    if isinstance(payload, dict):
        for key in ("created_at", "timestamp", "create_time"):
            raw = payload.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
            if isinstance(raw, (int, float)) and raw > 0:
                return datetime.fromtimestamp(float(raw), timezone.utc).isoformat()
    return datetime.fromtimestamp(float(fallback_ts), timezone.utc).isoformat()


def _detect_existing_compaction(messages: list[dict[str, Any]]) -> tuple[int, str] | None:
    """Return ``(index, summary_text)`` for the newest compaction boundary, if any."""
    for index in range(len(messages) - 1, -1, -1):
        rec = messages[index]
        payload = rec.get("message")
        if isinstance(payload, dict):
            meta = payload.get("metadata")
            if isinstance(meta, dict):
                if isinstance(meta.get("compaction_summary"), str) and meta["compaction_summary"].strip():
                    return index, meta["compaction_summary"].strip()
                if meta.get("kind") in _COMPACTION_TYPES and (text := _extract_message_text(rec)):
                    return index, text
            if (payload.get("isCompactSummary") is True or str(payload.get("type") or "").strip().lower() in _COMPACTION_TYPES):
                if text := _extract_message_text(rec):
                    return index, text
        text = _extract_message_text(rec)
        if text.startswith(CHECKPOINT_PREFIX) and (body := text[len(CHECKPOINT_PREFIX):].strip()):
            return index, body
    return None


def _clip(text: str, limit: int = _SUMMARY_EXCERPT_CHARS) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1].rstrip() + "…"


def build_deterministic_compaction_summary(
    conversation: dict[str, Any],
    persisted_records: list[dict[str, Any]],
    existing_summary: str = "",
) -> str:
    """Synthesize a deterministic, token-bounded compaction summary for imported history."""
    lines = [
        f"Imported conversation: {conversation['title']}",
        f"Origin: provider={conversation['provider']}, conversation_id={conversation['conversation_id']}, "
        f"source_id={conversation['source_id']}, messages={len(persisted_records)}",
    ]
    if existing_summary.strip():
        lines.extend(["", "## Prior Compaction Summary", existing_summary.strip()])

    users, assistants = [], []
    for rec in persisted_records:
        text = " ".join(p["text"] for p in rec.get("parts", []) if isinstance(p, dict) and p.get("type") == "text").strip()
        if not text:
            continue
        if rec["role"] == "user":
            users.append(_clip(text))
        elif rec["role"] == "assistant":
            assistants.append(_clip(text))

    if users:
        selected = users[:3] + (users[-3:] if len(users) > 3 else [])
        lines.extend(["", "## Key User Requests", *(f"- {item}" for item in selected)])
    if assistants:
        lines.extend(["", "## Latest Assistant Outcomes", *(f"- {item}" for item in assistants[-4:])])
    if persisted_records:
        lines.extend(["", f"Compacted anchor message id: {persisted_records[-1]['id']}"])

    summary = "\n".join(lines).strip()
    while estimate_tokens(summary) > _SUMMARY_MAX_TOKENS and len(summary) > 256:
        summary = summary[: int(len(summary) * 0.85)].rstrip() + "…"
    return summary


def _invoke_summary_builder(
    builder: Callable[..., str],
    conversation: dict[str, Any],
    persisted_records: list[dict[str, Any]],
    existing_summary: str,
) -> str:
    sig = inspect.signature(builder)
    positional = [
        p for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 3:
        raw = builder(conversation, persisted_records, existing_summary)
    elif len(positional) == 2:
        raw = builder(conversation, persisted_records)
    elif len(positional) == 1:
        raw = builder(persisted_records)
    else:
        raw = builder()
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("summary_builder must return a non-empty string")
    return raw.strip()


def _to_session_records(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    origin_base = {
        "source_id": conversation["source_id"],
        "provider": conversation["provider"],
        "conversation_id": conversation["conversation_id"],
        "title": conversation["title"],
    }
    output: list[dict[str, Any]] = []
    for ordinal, item in enumerate(conversation["messages"]):
        text = _extract_message_text(item)
        role = _normalize_role(item.get("role"))
        original_id = str(item.get("message_id") or f"msg-{ordinal}")
        envelope = {
            "id": f"imp_{conversation['source_id'][:12]}_{ordinal:04d}",
            "role": role,
            "created_at": _extract_created_at(item, conversation["imported_at"]),
            "parts": [
                {"type": "text", "text": text or "[non-text imported message]"},
                {"type": "meta", "meta": {"imported_origin": {
                    **origin_base,
                    "original_message_id": original_id,
                    "mapping_id": str(item.get("mapping_id") or original_id),
                    "original_role": str(item.get("role") or ""),
                    "ordinal": ordinal,
                }}},
            ],
        }
        output.append(build_node_memory_record(role, envelope))
    return output


def create_resumable_session_from_import(
    imported_store: ImportedConversations,
    import_id: str,
    *,
    target_node_dir: str | Path,
    session_id: str | None = None,
    title: str | None = None,
    summary_builder: Callable[..., str] | None = None,
) -> ImportedSessionResumeResult:
    """Create a new resumable session anchored on a compaction checkpoint of imported history."""
    if not isinstance(import_id, str) or not import_id.strip():
        raise ValueError("import_id must be a non-empty string")
    conversation = imported_store.get_conversation_with_messages(import_id.strip())
    if conversation is None:
        raise ImportedConversationNotFoundError(f"Imported conversation not found: {import_id}")
    raw_messages = conversation.get("messages") or []
    if not raw_messages:
        raise ValueError("Imported conversation contains no messages to resume")
    if session_id is not None and session_id != DEFAULT_SESSION_ID and not _SESSION_HEX_RE.fullmatch(session_id):
        raise ValueError("session_id must be 'default' or a 32-character lowercase hex identifier")

    resolved_session_id = session_id or uuid4().hex
    config_path = str(Path(target_node_dir).resolve() / "config.json")
    session_dir = session_directory(config_path, resolved_session_id)
    if (session_dir / "session.json").exists():
        raise SessionAlreadyExistsError(f"Session already exists: {resolved_session_id}")
    ensure_private_dir(session_dir)
    paths = resolve_node_storage_paths(config_path, resolved_session_id)

    replace_node_memory_records(paths["memory_path"], paths["messages_path"], _to_session_records(conversation))
    persisted_records = load_recent_node_memory_records(paths["memory_path"], paths["messages_path"], limit=None)
    compacted_until_id = persisted_records[-1]["id"]

    existing = _detect_existing_compaction(raw_messages)
    if existing is not None:
        boundary_index, existing_summary = existing
        tail_records = persisted_records[boundary_index + 1 :] if boundary_index < len(persisted_records) - 1 else []
        if not tail_records and summary_builder is None:
            summary, summary_source = existing_summary, "existing_compaction"
        elif summary_builder is not None:
            summary = _invoke_summary_builder(summary_builder, conversation, tail_records or persisted_records, existing_summary)
            summary_source = "custom_builder_with_existing_compaction"
        else:
            summary = build_deterministic_compaction_summary(
                conversation, tail_records, existing_summary=existing_summary,
            )
            summary_source = "extended_existing_compaction"
    elif summary_builder is not None:
        summary = _invoke_summary_builder(summary_builder, conversation, persisted_records, "")
        summary_source = "custom_builder"
    else:
        summary = build_deterministic_compaction_summary(conversation, persisted_records)
        summary_source = "deterministic_summary"

    checkpoint_records = project_checkpoint_records(persisted_records)
    if checkpoint_records:
        save_checkpoint(session_dir, checkpoint_records, summary)

    resolved_title = (title or conversation["title"] or "导入会话").strip()[:120]
    document = create_session(config_path, resolved_title, session_id=resolved_session_id, category="default")
    document["imported_origin"] = {
        "source_id": conversation["source_id"],
        "provider": conversation["provider"],
        "conversation_id": conversation["conversation_id"],
        "compacted_until_id": compacted_until_id,
        "imported_message_count": len(persisted_records),
        "summary_source": summary_source,
    }
    write_session(config_path, document)

    return ImportedSessionResumeResult(
        session_id=resolved_session_id,
        session_dir=str(session_dir),
        title=resolved_title,
        import_id=conversation["source_id"],
        provider=conversation["provider"],
        conversation_id=conversation["conversation_id"],
        imported_message_count=len(persisted_records),
        compacted_until_id=compacted_until_id,
        summary=summary,
        summary_source=summary_source,
    )


class ResumeImportedSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    title: str | None = Field(default=None, min_length=1, max_length=120)


class ImportedSessionResumeApi:
    """WebBackend API helper for resuming an imported conversation as a new session."""

    def __init__(self, core: Any) -> None:
        self.core = core

    def resume_imported_session(
        self,
        graph_id: str,
        node_id: str,
        source_id: str,
        payload: ResumeImportedSessionRequest | None = None,
        request: Request = None,
    ) -> dict[str, Any]:
        if request is not None and not has_owner_access(request):
            raise HTTPException(403, "Resuming imported sessions requires workspace owner access")
        if request is not None:
            self.core.node_ops.require_node_visible(node_id, graph_id, request)
        graph, node, config_path = self.core.node_ops._node_config_for_visibility(graph_id, node_id)
        config = node_config_service.read_strict(config_path)
        if config.get("type_id") != "agent_node" or config.get("type_id") not in SESSION_NODE_TYPES:
            raise HTTPException(422, "Only agent_node supports compaction-based imported session resume")
        node_dir = Path(config_path).parent

        def run_resume() -> ImportedSessionResumeResult:
            store = ImportedConversations(MemoryStore(node_dir, graph, node))
            return create_resumable_session_from_import(
                store,
                source_id,
                target_node_dir=node_dir,
                session_id=payload.session_id if payload is not None else None,
                title=payload.title if payload is not None else None,
            )

        try:
            result = run_memory_transaction(str(node_dir / "memory.md"), str(node_dir / "messages.jsonl"), run_resume)
        except ImportedConversationNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SessionAlreadyExistsError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

        graph_events = getattr(self.core, "graph_events", None)
        if graph_events is not None:
            graph_events.publish(graph, {"event": "node_sessions_changed", "node_instance_id": node})
        return result.to_dict()


__all__ = [
    "ImportedConversationNotFoundError",
    "ImportedSessionResumeApi",
    "ImportedSessionResumeResult",
    "ResumeImportedSessionRequest",
    "build_deterministic_compaction_summary",
    "create_resumable_session_from_import",
]
