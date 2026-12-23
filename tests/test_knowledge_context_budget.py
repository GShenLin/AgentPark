"""Tests for zero-LLM tiered context budgeting, RecallLedger, fast read init, and AND-first FTS."""
from __future__ import annotations

import time
from types import SimpleNamespace

from src.knowledge.context_budget import RecallLedger, apply_context_budget, render_chunk_tier
from src.knowledge.database import Database
from src.knowledge.reader import read_library
from src.knowledge.retrieval import search
from src.knowledge.skill_contracts import SearchLibrary
from src.knowledge.text import tokens


def _make_long_chunk(idx: int, topic: str) -> str:
    filler = f"Background paragraph about {topic} implementation details and deployment checklist. " * 25
    return f"# Section {idx}: {topic}\n## Key Mechanism\nThe {topic} module handles retries safely.\n{filler}"


def test_breadth_first_then_depth_budget_preserves_coverage_and_saves_tokens():
    hits = [
        {"chunk_id": i + 1, "score": 1.0 / (i + 1), "text": _make_long_chunk(i, f"topic_{i}")}
        for i in range(12)
    ]
    packed, budget = apply_context_budget(hits, query="topic_0 retries", max_tokens=1000)
    assert len(packed) == 12
    assert budget["used_tokens"] <= 1000
    assert budget["full_tokens"] > 5000
    assert budget["saved_ratio"] >= 0.75
    # Highest ranked hit gets deeper tier than lowest ranked hit.
    tier_rank = {"full": 3, "overview": 2, "abstract": 1, "ref": 0}
    assert tier_rank[packed[0]["tier"]] >= tier_rank[packed[-1]["tier"]]
    assert "Key Mechanism" in render_chunk_tier(hits[0]["text"], "overview", query="retries")


def test_recall_ledger_cools_served_chunks_across_turns_and_expires():
    ledger = RecallLedger(cooldown_turns=2, max_entries=100)
    hits = [
        {"chunk_id": 101, "score": 0.9, "text": _make_long_chunk(1, "alpha")},
        {"chunk_id": 102, "score": 0.8, "text": _make_long_chunk(2, "beta")},
        {"chunk_id": 103, "score": 0.7, "text": _make_long_chunk(3, "gamma")},
    ]
    # Turn 0: chunk 101 fits full/overview
    p0, _ = apply_context_budget(hits, query="alpha", max_tokens=700, recall_ledger=ledger)
    assert p0[0]["tier"] in {"full", "overview"}
    assert "cooled" not in p0[0]

    # Turn 1: chunk 101 is cooled to ref -> budget shifts to unseen chunks!
    ledger.advance_turn()
    p1, _ = apply_context_budget(hits, query="alpha", max_tokens=700, recall_ledger=ledger)
    assert p1[0]["tier"] == "ref" and p1[0]["cooled"] is True
    assert p1[0]["text"] == ""

    # Turn 2: cooldown_turns=2 expired -> chunk 101 is eligible again!
    ledger.advance_turn()
    p2, _ = apply_context_budget(hits, query="alpha", max_tokens=700, recall_ledger=ledger)
    assert "cooled" not in p2[0] and p2[0]["tier"] in {"full", "overview"}


def test_read_library_fast_init_and_and_first_ranking_with_max_tokens(tmp_path, monkeypatch):
    store = Database(tmp_path)
    store.initialize()
    now_ns = time.time_ns()
    with store.connect() as db:
        cur = db.execute(
            "INSERT INTO documents(path,size,mtime_ns,seen,state,revision,active_revision,chunk_count,title) "
            "VALUES('docs/guide.md', 4096, ?, 1, 'ready', 'r1', 'r1', 3, 'Guide')",
            (now_ns,),
        )
        doc_id = cur.lastrowid
        texts = [
            "# Noise A\nGeneral server settings and logging.\n" + ("server details " * 80),
            "# Codex Runtime\n## Dynamic Tools\nCodex app-server supports per-callId cancellation.\n" + ("runtime detail " * 80),
            "# Noise B\nGeneral server startup timeout notes.\n" + ("server timeout " * 80),
        ]
        for idx, text in enumerate(texts):
            db.execute(
                "INSERT INTO chunks(document_id,revision,ordinal,page,line,text,tokens,location,embedded,active) "
                "VALUES(?,?,?,?,?,?,?,?,0,0)",
                (doc_id, "r1", idx, None, idx * 20 + 1, text, tokens(text), "{}"),
            )
        db.execute("UPDATE chunks SET active=1 WHERE document_id=?", (doc_id,))
        db.execute("UPDATE job SET status='completed' WHERE id=1")

    init_calls = []
    real_init = Database.initialize
    monkeypatch.setattr(Database, "initialize", lambda self: (init_calls.append(self.path), real_init(self))[1])

    config = SimpleNamespace(index_configured=False, dimensions=0)
    req = SearchLibrary(action="search", library_id="lib1", query="Codex cancellation server", limit=10, mode="keyword", max_tokens=300)
    res = read_library(tmp_path, config, tmp_path, req)

    # Read path skipped initialize() completely because inode was already verified!
    assert init_calls == []
    # Exact AND match ("Codex" + "cancellation" + "server") ranks #1 ahead of OR-only noise chunks.
    assert res["matches"][0]["chunk_id"] == 2
    assert res["matches"][0]["score"] > res["matches"][1]["score"] * 5
    # Budget summary is present and saved significant tokens.
    assert res["budget"]["used_tokens"] <= 300
    assert res["budget"]["saved_ratio"] > 0.5

    # Default search without max_tokens remains unchanged (no budget key, full text).
    raw_res = search(store, config, "Codex cancellation", limit=5, mode="keyword")
    assert "budget" not in raw_res
    assert len(raw_res["matches"][0]["text"]) > 1000
