from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from src.conversation_context.checkpoint import load_checkpoint
from src.conversation_context.settings import ConversationSettings
from src.conversation_context.window import CHECKPOINT_PREFIX, ConversationWindow, replay_history
from src.conversation_import.chatgpt import parse_conversation as parse_chatgpt
from src.conversation_import.claude import parse_conversation as parse_claude
from src.conversation_import.resume import (
    ImportedConversationNotFoundError,
    ImportedSessionResumeApi,
    ResumeImportedSessionRequest,
    create_resumable_session_from_import,
    project_checkpoint_records,
)
from src.conversation_import.store import ImportedConversations
from src.long_term_memory.store import MemoryStore
from src.node_storage.memory.writer import append_node_memory_entry
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_conversation import read_conversation
from src.node_storage.node_memory_records import read_jsonl_records
from src.node_storage.node_session_store import read_session
from src.web_backend.graph_event_stream import GraphEventStreamStore


def _chatgpt_export(identity: str = "chat-resume-1") -> dict:
    def msg(key: str, role: str, text: str, metadata: dict | None = None) -> dict:
        return {
            "id": key,
            "author": {"role": role},
            "create_time": 1730000000,
            "content": {"content_type": "text", "parts": [text]},
            "metadata": metadata or {},
        }

    return {
        "id": identity,
        "title": "架构重构讨论",
        "current_node": "a2",
        "mapping": {
            "root": {"id": "root", "parent": None, "children": ["u1"], "message": None},
            "u1": {"id": "u1", "parent": "root", "children": ["a1"], "message": msg("u1", "user", "请评估网关计费模块")},
            "a1": {"id": "a1", "parent": "u1", "children": ["u2"], "message": msg("a1", "assistant", "建议新增 pricing.py 与覆盖率字段")},
            "u2": {"id": "u2", "parent": "a1", "children": ["a2"], "message": msg("u2", "user", "确认：保留既有 token 字段")},
            "a2": {"id": "a2", "parent": "u2", "children": [], "message": msg("a2", "assistant", "已确认兼容方案并整理清单")},
        },
    }


def _project_for_window(records: list[dict]) -> list[dict]:
    return [
        {
            "role": rec["role"],
            "content": " ".join(p["text"] for p in rec["parts"] if p.get("type") == "text"),
        }
        for rec in records
    ]


def test_resume_imported_session_preserves_scrollback_and_replays_only_checkpoint_plus_new_turns(tmp_path):
    node_dir = tmp_path / "node"
    node_dir.mkdir(parents=True)
    memory_store = MemoryStore(node_dir, "default", "agent_1")
    imported_store = ImportedConversations(memory_store)
    source = parse_chatgpt(_chatgpt_export())
    imported_store.save([source])

    result = create_resumable_session_from_import(
        imported_store,
        source.source_id,
        target_node_dir=node_dir,
    )
    assert result.import_id == source.source_id
    assert result.provider == "chatgpt"
    assert result.imported_message_count == 4
    assert result.summary_source == "deterministic_summary"
    assert "架构重构讨论" in result.summary
    assert result.compacted_until_id in result.summary

    config_path = str(node_dir / "config.json")
    session_doc = read_session(config_path, result.session_id)
    assert session_doc["title"] == "架构重构讨论"
    assert session_doc["imported_origin"]["compacted_until_id"] == result.compacted_until_id

    paths = resolve_node_storage_paths(config_path, result.session_id)
    persisted = read_jsonl_records(paths["messages_path"])
    assert len(persisted) == 4
    assert persisted[-1]["id"] == result.compacted_until_id

    # Every imported message is preserved in UI scrollback and tagged with imported_origin metadata.
    scrollback = read_conversation(paths["memory_path"], paths["messages_path"], running=False)
    assert len(scrollback) == 4
    for msg in scrollback:
        meta_parts = [p for p in msg["parts"] if p.get("type") == "meta"]
        assert len(meta_parts) == 1
        assert meta_parts[0]["meta"]["imported_origin"]["source_id"] == source.source_id

    # Checkpoint is anchored at all 4 imported messages using the canonical agent_history fingerprint.
    session_dir = Path(result.session_dir)
    covered, loaded_summary = load_checkpoint(session_dir, project_checkpoint_records(persisted))
    assert covered == 4
    assert loaded_summary == result.summary

    # Now append new post-import turns and verify ConversationWindow / replay sends ONLY
    # the compaction checkpoint summary + post-import messages (never the 4 imported messages!).
    append_node_memory_entry(paths["memory_path"], paths["messages_path"], "user", "继续讨论第二步实现")
    append_node_memory_entry(paths["memory_path"], paths["messages_path"], "assistant", "好的，第二步我们开始写测试")

    all_records = read_jsonl_records(paths["messages_path"])
    assert len(all_records) == 6
    checkpoint_records = project_checkpoint_records(all_records)
    projected = _project_for_window(all_records)

    replayed = replay_history(session_dir, checkpoint_records, projected)
    assert len(replayed) == 3
    assert replayed[0]["role"] == "assistant"
    assert replayed[0]["content"] == CHECKPOINT_PREFIX + result.summary
    assert [m["content"] for m in replayed[1:]] == ["继续讨论第二步实现", "好的，第二步我们开始写测试"]

    window = ConversationWindow(session_dir, ConversationSettings(), lambda _prompt: (_ for _ in ()).throw(AssertionError("should not compact")))
    restored = window.restore(checkpoint_records, projected)
    assert restored == replayed

    # Full UI scrollback still has all 6 messages (4 imported + 2 new).
    full_scrollback = read_conversation(paths["memory_path"], paths["messages_path"], running=False)
    assert len(full_scrollback) == 6


def test_resume_reuses_existing_compaction_boundary_and_supports_custom_summary_builder(tmp_path):
    node_dir = tmp_path / "node"
    node_dir.mkdir(parents=True)
    imported_store = ImportedConversations(MemoryStore(node_dir, "default", "agent_1"))

    claude_raw = {
        "uuid": "claude-conv-1",
        "name": "Existing Boundary Chat",
        "chat_messages": [
            {"uuid": "m1", "sender": "human", "text": "Old question"},
            {"uuid": "m2", "sender": "assistant", "text": "Old answer"},
            {
                "uuid": "m3",
                "sender": "assistant",
                "text": "Earlier compacted state: service A migrated to v2.",
                "isCompactSummary": True,
            },
        ],
    }
    conv = parse_claude(claude_raw)
    imported_store.save([conv])

    resumed = create_resumable_session_from_import(imported_store, conv.source_id, target_node_dir=node_dir)
    assert resumed.summary_source == "existing_compaction"
    assert resumed.summary == "Earlier compacted state: service A migrated to v2."

    # When post-boundary messages exist, extend the existing summary deterministically
    claude_extended = {
        "uuid": "claude-conv-2",
        "name": "Extended Boundary Chat",
        "chat_messages": [
            {"uuid": "m1", "sender": "human", "text": "Old question"},
            {"uuid": "m2", "sender": "assistant", "text": "Compact state v1", "isCompactSummary": True},
            {"uuid": "m3", "sender": "human", "text": "Now add telemetry"},
            {"uuid": "m4", "sender": "assistant", "text": "Added OpenTelemetry spans"},
        ],
    }
    conv2 = parse_claude(claude_extended)
    imported_store.save([conv2])
    resumed2 = create_resumable_session_from_import(imported_store, conv2.source_id, target_node_dir=node_dir)
    assert resumed2.summary_source == "extended_existing_compaction"
    assert "Compact state v1" in resumed2.summary
    assert "Added OpenTelemetry spans" in resumed2.summary

    # Custom summary_builder works and rejects empty output
    resumed_custom = create_resumable_session_from_import(
        imported_store,
        conv.source_id,
        target_node_dir=node_dir,
        summary_builder=lambda conversation, records, existing: f"CUSTOM({conversation['title']}): {len(records)} | {existing}",
    )
    assert resumed_custom.summary_source == "custom_builder_with_existing_compaction"
    assert resumed_custom.summary.startswith("CUSTOM(Existing Boundary Chat):")

    with pytest.raises(ValueError, match="non-empty string"):
        create_resumable_session_from_import(
            imported_store,
            conv.source_id,
            target_node_dir=node_dir,
            summary_builder=lambda _records: "   ",
        )


def test_resume_errors_and_web_api_helper(tmp_path):
    node_dir = tmp_path / "memories" / "default" / "agent_1"
    node_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config_path.write_text(json.dumps({"id": "agent_1", "type_id": "agent_node", "name": "Agent 1"}), encoding="utf-8")

    memory_store = MemoryStore(node_dir, "default", "agent_1")
    imported_store = ImportedConversations(memory_store)
    source = parse_chatgpt(_chatgpt_export("api-chat-1"))
    imported_store.save([source])

    with pytest.raises(ImportedConversationNotFoundError):
        create_resumable_session_from_import(imported_store, "missing-id", target_node_dir=node_dir)

    with pytest.raises(ValueError, match="session_id"):
        create_resumable_session_from_import(imported_store, source.source_id, target_node_dir=node_dir, session_id="bad-id")

    graph_events = GraphEventStreamStore()

    class _NodeOps:
        def require_node_visible(self, node_id, graph_id, request):
            return None

        def _node_config_for_visibility(self, graph_id, node_id):
            return graph_id, node_id, str(config_path)

    core = SimpleNamespace(node_ops=_NodeOps(), graph_events=graph_events)
    api = ImportedSessionResumeApi(core)

    resp = api.resume_imported_session(
        "default",
        "agent_1",
        source.source_id,
        payload=ResumeImportedSessionRequest(title="续聊：架构重构"),
    )
    assert resp["title"] == "续聊：架构重构"
    assert resp["imported_message_count"] == 4
    assert graph_events.get_global_version() == 1
    assert graph_events.get("default")["event"] == "node_sessions_changed"

    with pytest.raises(HTTPException) as missing_exc:
        api.resume_imported_session("default", "agent_1", "nonexistent-source")
    assert missing_exc.value.status_code == 404

    config_path.write_text(json.dumps({"id": "agent_1", "type_id": "codex_node", "name": "Codex 1"}), encoding="utf-8")
    with pytest.raises(HTTPException) as unsupported_exc:
        api.resume_imported_session("default", "agent_1", source.source_id)
    assert unsupported_exc.value.status_code == 422
