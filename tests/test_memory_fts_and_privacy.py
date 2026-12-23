"""Tests for FTS5 hybrid memory search, stat-gated sync, progressive disclosure, and secret redaction."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.conversation_import.chatgpt import parse_conversation
from src.conversation_import.store import ImportedConversations
from src.long_term_memory import store as store_module
from src.long_term_memory.contracts import encode
from src.long_term_memory.fts_index import act_r_activation
from src.long_term_memory.pipeline import MemoryPipeline
from src.long_term_memory.privacy import redact
from src.long_term_memory.retrieval import MemoryReader
from src.long_term_memory.settings import MemorySettings
from src.long_term_memory.sources import load_sources
from src.long_term_memory.store import MemoryStore
from src.long_term_memory.tools import install_tools, memory_timeline, read_node_memory
from src.node_storage.node_memory_records import write_jsonl_records


def _turn_records(trace: str, user: str, answer: str, age_sec: int) -> list[dict]:
    ts = datetime.fromtimestamp(time.time() - age_sec, timezone.utc).isoformat()
    return [
        {"id": f"{trace}-u", "role": "user", "trace_id": trace, "created_at": ts, "parts": [{"type": "text", "text": user}]},
        {"id": f"{trace}-a", "role": "assistant", "trace_id": trace, "created_at": ts, "parts": [{"type": "text", "text": answer}]},
    ]


class _EchoModel:
    def complete(self, phase, _instructions, payload):
        if phase == "extract":
            text = "\n".join(r["text"] for r in payload["records"])
            return encode({"rollout_summary": text, "rollout_slug": payload["trace_id"]})
        return encode({
            "memory_summary": (
                "v1\n\n## User Profile\n\n## User preferences\n\n## General Tips\n\n## What's in Memory\n"
                + "\n".join(f"- memory:{s['id']}" for s in payload["sources"])
            ),
            "source_ids": [s["id"] for s in payload["sources"]],
        })


def test_stat_gated_refresh_skips_disk_reload_until_history_changes(tmp_path, monkeypatch):
    folder = tmp_path / "node"
    folder.mkdir()
    write_jsonl_records(str(folder / "messages.jsonl"), _turn_records("t1", "alpha-token", "ok", 7200))
    mem = MemoryStore(folder, "g", "n")
    MemoryPipeline(mem, _EchoModel(), MemorySettings()).run()

    load_calls = []
    real_load = store_module.load_sources
    monkeypatch.setattr(store_module, "load_sources", lambda d: (load_calls.append(d), real_load(d))[1])

    reader = MemoryReader(mem)
    assert reader.search("alpha-token")["total"] == 1
    assert reader.search("alpha-token")["total"] == 1
    sid = reader.search("alpha-token")["matches"][0]["source_id"]
    assert "alpha-token" in reader.read(sid)["content"]
    # Zero disk reloads because pipeline.run() already stamped history_sig!
    assert load_calls == []

    # Same-size atomic overwrite still triggers resync via inode/mtime signature.
    write_jsonl_records(str(folder / "messages.jsonl"), _turn_records("t1", "bravo-token", "ok", 7200))
    assert reader.search("alpha-token")["total"] == 0
    assert len(load_calls) == 1


def test_fts5_hybrid_multiword_and_or_cjk_punctuation_and_legacy_rebuild(tmp_path):
    folder = tmp_path / "node"
    folder.mkdir()
    rows = (
        _turn_records("t-both", "Codex app-server handles per-callId cancellation cleanly.", "并发回包隔离已验证", 10800)
        + _turn_records("t-only-one", "Codex CLI path lookup helper.", "No cancel logic here", 9000)
        + _turn_records("t-other", "Unrelated database migration note.", "Done", 8000)
    )
    write_jsonl_records(str(folder / "messages.jsonl"), rows)
    mem = MemoryStore(folder, "g", "n")
    MemoryPipeline(mem, _EchoModel(), MemorySettings()).run()
    reader = MemoryReader(mem)

    # Non-adjacent multi-word query: full AND match ranks #1 ahead of partial OR-widened match!
    multi = reader.search("Codex cancellation")
    assert multi["total"] == 2
    assert multi["matches"][0]["trace_id"] == "t-both"
    assert multi["matches"][1]["trace_id"] == "t-only-one"
    assert multi["matches"][0]["est_tokens"] >= 1

    # CJK substring via trigram FTS5
    cjk = reader.search("并发回包")
    assert cjk["total"] == 1 and cjk["matches"][0]["trace_id"] == "t-both"

    # Special FTS5 syntax characters never throw OperationalError
    weird = reader.search('Codex "broken" (paren) -dash:1*')
    assert isinstance(weird["matches"], list)

    # Forgetting immediately removes from FTS5 index
    both_id = multi["matches"][0]["source_id"]
    mem.forget_source(both_id)
    assert reader.search("并发回包")["total"] == 0

    # Legacy DB without fts_version rebuilds FTS5 transparently on reopen
    with mem.connect() as db:
        db.execute("DELETE FROM sync_meta WHERE key='fts_version'")
    reopened = MemoryStore(folder, "g", "n")
    assert MemoryReader(reopened).search("database migration")["total"] == 1


def test_imported_conversations_multiword_and_cjk_fts5(tmp_path):
    mem = MemoryStore(tmp_path / "node", "g", "n")
    raw = {
        "id": "conv-fts",
        "title": "架构优化讨论",
        "current_node": "a1",
        "mapping": {
            "root": {"id": "root", "parent": None, "children": ["u1"], "message": None},
            "u1": {
                "id": "u1", "parent": "root", "children": ["a1"],
                "message": {"id": "u1", "author": {"role": "user"}, "create_time": None,
                            "content": {"content_type": "text", "parts": ["如何提升检索吞吐量？"]}},
            },
            "a1": {
                "id": "a1", "parent": "u1", "children": [],
                "message": {"id": "a1", "author": {"role": "assistant"}, "create_time": None,
                            "content": {"content_type": "text", "parts": ["使用 SQLite FTS5 trigram 实现百倍加速与并发隔离。"]}},
            },
        },
    }
    ImportedConversations(mem).save([parse_conversation(raw)])
    reader = MemoryReader(mem)
    assert reader.search("SQLite trigram")["total"] == 1
    assert reader.search("百倍加速")["total"] == 1


def test_timeline_and_batch_read_progressive_disclosure(tmp_path):
    folder = tmp_path / "node"
    folder.mkdir()
    rows = []
    for i in range(5):
        rows.extend(_turn_records(f"t{i}", f"Topic {i} unique-marker-{i}", f"Reply {i}", 20000 - i * 1000))
    write_jsonl_records(str(folder / "messages.jsonl"), rows)
    mem = MemoryStore(folder, "g", "n")
    MemoryPipeline(mem, _EchoModel(), MemorySettings()).run()
    reader = MemoryReader(mem)
    agent = SimpleNamespace(_agentpark_memory_reader=reader)

    anchor_id = reader.search("unique-marker-2")["matches"][0]["source_id"]
    tl = json.loads(memory_timeline(anchor_id, before=1, after=2, agent=agent))
    assert [e["trace_id"] for e in tl["entries"]] == ["t1", "t2", "t3", "t4"]
    assert [e["is_anchor"] for e in tl["entries"]] == [False, True, False, False]

    ids = [e["source_id"] for e in tl["entries"][:2]]
    missing_id = "0" * 64
    batch = json.loads(read_node_memory(source_ids=ids + [missing_id], limit=12000, agent=agent))
    assert len(batch["items"]) == 2
    assert batch["errors"] and batch["errors"][0]["source_id"] == missing_id

    # ACT-R prefers fresh/used memory over stale unused memory
    now = time.time()
    assert act_r_activation(now - 3600, None, 1, now) > act_r_activation(now - 25 * 86400, None, 1, now)
    assert act_r_activation(now - 86400, now - 3600, 5, now) > act_r_activation(now - 86400, None, 0, now)

    # Tool installation exposes lean 5-tool set with no node_id leak
    registered = []
    class _Reg:
        def register_external_tool(self, decl, fn):
            assert "node_id" not in decl["function"]["parameters"]["properties"]
            registered.append(fn.__name__)
    install_tools(SimpleNamespace(tools=_Reg()), reader)
    assert set(registered) == {
        "search_node_memory", "memory_timeline", "read_node_memory", "add_node_memory_note", "forget_node_memory"
    }


def test_secret_redaction_covers_vendor_tokens_headers_urls_and_preserves_placeholders():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturePayload12345"
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtestkeydata\n-----END RSA PRIVATE KEY-----"
    sample = "\n".join([
        "openai=sk-proj-AbCdEfGhIjKlMnOpQrStUv",
        "anthropic=sk-ant-api03-AbCdEfGhIjKlMnOpQrStUv",
        "aws=AKIAIOSFODNN7EXAMPLE",
        "github=ghp_1234567890abcdefghijklmnop",
        "gitlab=glpat-abcdefghijklmnop1234",
        "slack=xoxb-1234567890-1234567890-abcdef",
        "stripe=sk_live_1234567890abcdefghijklmn",
        "google=AIzaSyDaGmWKa4JsXZ-HjGw7ISLn_3namBGqeQe",
        "hf=hf_abcdefghijklmnopqrstuvwxyz1234",
        f"jwt={jwt}",
        pem,
        "url=https://admin:supersecretpass@db.example.com/app?api_key=tok12345678",
        "Authorization: Bearer my-live-bearer-token-9999",
        "Cookie: session_id=verysecretcookievalue",
        'DB_PASSWORD="myRealPassword123!"',
        "SAFE_PLACEHOLDER_PASSWORD=changeme",
        "ENV_REF_SECRET=$MY_ENV_SECRET",
    ])
    cleaned = redact(sample)
    for leaked in (
        "sk-proj-AbCdEf", "sk-ant-api03-", "AKIAIOSFODNN7EXAMPLE", "ghp_123456",
        "glpat-abcdef", "xoxb-123456", "sk_live_123456", "AIzaSyDaGm",
        "hf_abcdef", "signaturePayload12345", "MIIEowIBAAKCAQEAtestkeydata",
        "supersecretpass", "tok12345678", "my-live-bearer-token-9999",
        "verysecretcookievalue", "myRealPassword123!",
    ):
        assert leaked not in cleaned, f"Secret leaked: {leaked}"
    assert "SAFE_PLACEHOLDER_PASSWORD=changeme" in cleaned
    assert "ENV_REF_SECRET=$MY_ENV_SECRET" in cleaned
    assert "https://admin:[REDACTED]@db.example.com/app?api_key=[REDACTED]" in cleaned
