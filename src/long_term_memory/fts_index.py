"""SQLite FTS5 dual-index (unicode61 BM25 + trigram CJK/substring) and ACT-R ranking."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from typing import Any

from src.conversation_import.chatgpt import searchable_text

FTS_INDEX_VERSION = "1"
RRF_K = 60.0
WIDENED_OR_WEIGHT = 0.05
_TOKEN_RE = re.compile(r"[0-9A-Za-z_]+|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

FTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_sources_status_updated ON sources(status, updated_at DESC, id);
CREATE INDEX IF NOT EXISTS idx_imported_conv_forgotten ON imported_conversations(forgotten, imported_at DESC, id);

CREATE VIRTUAL TABLE IF NOT EXISTS sources_fts USING fts5(
    summary, slug, content='sources', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS sources_trigram_fts USING fts5(
    summary, content='sources', content_rowid='rowid', tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS trg_sources_fts_ai AFTER INSERT ON sources BEGIN
    INSERT INTO sources_fts(rowid, summary, slug) VALUES (new.rowid, new.summary, new.slug);
    INSERT INTO sources_trigram_fts(rowid, summary) VALUES (new.rowid, new.summary);
END;
CREATE TRIGGER IF NOT EXISTS trg_sources_fts_ad AFTER DELETE ON sources BEGIN
    INSERT INTO sources_fts(sources_fts, rowid, summary, slug) VALUES('delete', old.rowid, old.summary, old.slug);
    INSERT INTO sources_trigram_fts(sources_trigram_fts, rowid, summary) VALUES('delete', old.rowid, old.summary);
END;
CREATE TRIGGER IF NOT EXISTS trg_sources_fts_au AFTER UPDATE OF summary, slug ON sources BEGIN
    INSERT INTO sources_fts(sources_fts, rowid, summary, slug) VALUES('delete', old.rowid, old.summary, old.slug);
    INSERT INTO sources_fts(rowid, summary, slug) VALUES (new.rowid, new.summary, new.slug);
    INSERT INTO sources_trigram_fts(sources_trigram_fts, rowid, summary) VALUES('delete', old.rowid, old.summary);
    INSERT INTO sources_trigram_fts(rowid, summary) VALUES (new.rowid, new.summary);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS imported_messages_fts USING fts5(
    search_text, content='imported_messages', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS imported_messages_trigram_fts USING fts5(
    search_text, content='imported_messages', content_rowid='rowid', tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS trg_imported_msgs_fts_ai AFTER INSERT ON imported_messages BEGIN
    INSERT INTO imported_messages_fts(rowid, search_text) VALUES (new.rowid, new.search_text);
    INSERT INTO imported_messages_trigram_fts(rowid, search_text) VALUES (new.rowid, new.search_text);
END;
CREATE TRIGGER IF NOT EXISTS trg_imported_msgs_fts_ad AFTER DELETE ON imported_messages BEGIN
    INSERT INTO imported_messages_fts(imported_messages_fts, rowid, search_text) VALUES('delete', old.rowid, old.search_text);
    INSERT INTO imported_messages_trigram_fts(imported_messages_trigram_fts, rowid, search_text) VALUES('delete', old.rowid, old.search_text);
END;
CREATE TRIGGER IF NOT EXISTS trg_imported_msgs_fts_au AFTER UPDATE OF search_text ON imported_messages BEGIN
    INSERT INTO imported_messages_fts(imported_messages_fts, rowid, search_text) VALUES('delete', old.rowid, old.search_text);
    INSERT INTO imported_messages_fts(rowid, search_text) VALUES (new.rowid, new.search_text);
    INSERT INTO imported_messages_trigram_fts(imported_messages_trigram_fts, rowid, search_text) VALUES('delete', old.rowid, old.search_text);
    INSERT INTO imported_messages_trigram_fts(rowid, search_text) VALUES (new.rowid, new.search_text);
END;
"""


def ensure_fts_indexes(db: sqlite3.Connection) -> None:
    """Create FTS5 tables/triggers idempotently and rebuild once for legacy databases."""
    db.executescript(FTS_SCHEMA)
    row = db.execute("SELECT value FROM sync_meta WHERE key='fts_version'").fetchone()
    if row is not None and row[0] == FTS_INDEX_VERSION:
        return
    for table in ("sources_fts", "sources_trigram_fts", "imported_messages_fts", "imported_messages_trigram_fts"):
        db.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
    db.execute("INSERT OR REPLACE INTO sync_meta(key, value) VALUES('fts_version', ?)", (FTS_INDEX_VERSION,))


def act_r_activation(updated_at: float, last_used: float | None, usage_count: int, now: float | None = None) -> float:
    """ACT-R inspired recency + usage activation score (higher is more salient)."""
    ts_now = time.time() if now is None else now
    recency_ts = max(float(updated_at), float(last_used or 0.0))
    age_days = max(0.05, (ts_now - recency_ts) / 86400.0)
    base = age_days ** -0.5
    reinforcement = 0.35 * min(max(int(usage_count), 0), 20) * (age_days ** -0.25)
    return math.log1p(base + reinforcement)


def estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _extract_tokens(query: str) -> list[str]:
    seen: set[str] = set()
    tokens: list[str] = []
    for match in _TOKEN_RE.findall(query):
        key = match.casefold()
        if key not in seen:
            seen.add(key)
            tokens.append(match)
    return tokens


def _match_lines(summary: str, query: str, tokens: list[str], limit: int = 3) -> list[dict[str, Any]]:
    folded = query.casefold()
    folded_tokens = [tok.casefold() for tok in tokens if tok]
    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for line_no, line in enumerate(summary.splitlines(), start=1):
        low = line.casefold()
        if folded in low:
            exact.append({"line": line_no, "text": line[:500]})
            if len(exact) >= limit:
                return exact
        elif folded_tokens and any(tok in low for tok in folded_tokens):
            if len(partial) < limit:
                partial.append({"line": line_no, "text": line[:500]})
    return exact or partial


def _add_rrf(scores: dict[str, float], rows: list[sqlite3.Row], weight: float = 1.0) -> None:
    for rank_idx, row in enumerate(rows, start=1):
        source_id = row["id"]
        scores[source_id] = scores.get(source_id, 0.0) + weight / (RRF_K + rank_idx)


def search_sources_hybrid(
    db: sqlite3.Connection,
    query: str,
    *,
    cutoff: float,
    candidate_limit: int = 100,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Hybrid BM25 (unicode61 AND->OR) + trigram substring + ACT-R salience search over sources."""
    clean = query.strip()
    if not clean:
        return []
    tokens = _extract_tokens(clean)
    scores: dict[str, float] = {}
    row_map: dict[str, sqlite3.Row] = {}

    def _record(rows: list[sqlite3.Row], weight: float) -> None:
        for row in rows:
            row_map.setdefault(row["id"], row)
        _add_rrf(scores, rows, weight=weight)

    base_select = (
        "SELECT s.id, s.trace_id, s.slug, s.summary, s.updated_at, s.last_used, s.usage_count "
        "FROM {fts} JOIN sources s ON s.rowid = {fts}.rowid "
        "WHERE {fts} MATCH ? AND s.status='succeeded' AND COALESCE(s.last_used, s.updated_at)>=? "
        "AND s.id NOT IN (SELECT id FROM suppressed) "
        "ORDER BY {order} LIMIT ?"
    )

    # Leg 1: Word-level BM25 via unicode61 FTS5 (strict AND; OR widening only for multi-word queries).
    has_multi_word = len(clean.split()) >= 2
    has_cjk = bool(_CJK_RE.search(clean))
    if tokens and not has_cjk:
        and_expr = " AND ".join(_fts_quote(tok) for tok in tokens)
        and_rows = db.execute(
            base_select.format(fts="sources_fts", order="bm25(sources_fts), s.updated_at DESC"),
            (and_expr, cutoff, candidate_limit),
        ).fetchall()
        _record(and_rows, weight=1.0)
        if has_multi_word and len(tokens) >= 2 and len(scores) < candidate_limit:
            or_expr = " OR ".join(_fts_quote(tok) for tok in tokens)
            or_rows = db.execute(
                base_select.format(fts="sources_fts", order="bm25(sources_fts), s.updated_at DESC"),
                (or_expr, cutoff, candidate_limit),
            ).fetchall()
            _record(or_rows, weight=WIDENED_OR_WEIGHT)

    # Leg 2: Trigram FTS5 for CJK substrings, or substring fallback when word-level FTS missed.
    if len(clean) >= 3 and (has_cjk or not scores):
        tri_rows = db.execute(
            base_select.format(fts="sources_trigram_fts", order="s.updated_at DESC, s.id"),
            (_fts_quote(clean), cutoff, candidate_limit),
        ).fetchall()
        _record(tri_rows, weight=1.25)

    # Mixed CJK + ASCII multi-word fallback via unicode61 when trigram phrase didn't match verbatim.
    if has_cjk and tokens and not scores:
        and_expr = " AND ".join(_fts_quote(tok) for tok in tokens)
        _record(
            db.execute(
                base_select.format(fts="sources_fts", order="bm25(sources_fts), s.updated_at DESC"),
                (and_expr, cutoff, candidate_limit),
            ).fetchall(),
            weight=1.0,
        )

    # Rare ultra-short (1-2 char) fallback where trigram cannot index <3 chars.
    if len(clean) < 3 and not scores:
        short_rows = db.execute(
            "SELECT id, trace_id, slug, summary, updated_at, last_used, usage_count FROM sources "
            "WHERE status='succeeded' AND COALESCE(last_used, updated_at)>=? "
            "AND id NOT IN (SELECT id FROM suppressed) AND instr(lower(summary), ?) > 0 "
            "ORDER BY updated_at DESC, id LIMIT ?",
            (cutoff, clean.casefold(), candidate_limit),
        ).fetchall()
        _record(short_rows, weight=1.0)

    if not scores:
        return []

    ts_now = time.time() if now is None else now
    ranked_ids = sorted(
        scores,
        key=lambda sid: (
            scores[sid] + 0.002 * act_r_activation(
                row_map[sid]["updated_at"], row_map[sid]["last_used"], row_map[sid]["usage_count"], ts_now
            ),
            row_map[sid]["updated_at"],
            sid,
        ),
        reverse=True,
    )
    hits: list[dict[str, Any]] = []
    for sid in ranked_ids:
        row = row_map[sid]
        summary = row["summary"]
        hits.append({
            "source_id": sid,
            "trace_id": row["trace_id"],
            "slug": row["slug"],
            "updated_at": row["updated_at"],
            "est_tokens": estimate_tokens(summary),
            "matches": _match_lines(summary, clean, tokens),
        })
    return hits


def search_imported_hybrid(
    db: sqlite3.Connection,
    query: str,
    *,
    candidate_limit: int = 200,
) -> list[dict[str, Any]]:
    """Indexed FTS5 (trigram + unicode61 BM25) search across imported conversations."""
    clean = query.strip()
    if not clean:
        return []
    folded = clean.casefold()
    tokens = _extract_tokens(clean)
    conv_scores: dict[str, float] = {}
    conv_meta: dict[str, sqlite3.Row] = {}
    conv_msgs: dict[str, list[sqlite3.Row]] = {}
    seen_msg_keys: set[tuple[str, int]] = set()

    msg_sql = (
        "SELECT m.source_id, m.ordinal, m.message_id, m.mapping_id, m.role, m.record, m.search_text, "
        "c.provider, c.conversation_id, c.title, c.imported_at "
        "FROM {fts} JOIN imported_messages m ON m.rowid = {fts}.rowid "
        "JOIN imported_conversations c ON c.id = m.source_id "
        "WHERE {fts} MATCH ? AND c.forgotten=0 "
        "ORDER BY {order} LIMIT ?"
    )

    def _collect(rows: list[sqlite3.Row], weight: float) -> None:
        for rank_idx, row in enumerate(rows, start=1):
            sid = row["source_id"]
            conv_meta.setdefault(sid, row)
            conv_scores[sid] = conv_scores.get(sid, 0.0) + weight / (RRF_K + rank_idx)
            key = (sid, row["ordinal"])
            if key not in seen_msg_keys and len(conv_msgs.get(sid, ())) < 3:
                seen_msg_keys.add(key)
                conv_msgs.setdefault(sid, []).append(row)

    has_multi_word = len(clean.split()) >= 2
    has_cjk = bool(_CJK_RE.search(clean))
    if tokens and not has_cjk:
        and_expr = " AND ".join(_fts_quote(tok) for tok in tokens)
        _collect(
            db.execute(
                msg_sql.format(fts="imported_messages_fts", order="bm25(imported_messages_fts), m.ordinal"),
                (and_expr, candidate_limit),
            ).fetchall(),
            weight=1.0,
        )
        if has_multi_word and len(tokens) >= 2 and len(conv_scores) < candidate_limit:
            or_expr = " OR ".join(_fts_quote(tok) for tok in tokens)
            _collect(
                db.execute(
                    msg_sql.format(fts="imported_messages_fts", order="bm25(imported_messages_fts), m.ordinal"),
                    (or_expr, candidate_limit),
                ).fetchall(),
                weight=WIDENED_OR_WEIGHT,
            )

    if len(clean) >= 3 and (has_cjk or not conv_scores):
        _collect(
            db.execute(
                msg_sql.format(fts="imported_messages_trigram_fts", order="c.imported_at DESC, m.ordinal"),
                (_fts_quote(clean), candidate_limit),
            ).fetchall(),
            weight=1.25,
        )

    if has_cjk and tokens and not conv_scores:
        and_expr = " AND ".join(_fts_quote(tok) for tok in tokens)
        _collect(
            db.execute(
                msg_sql.format(fts="imported_messages_fts", order="bm25(imported_messages_fts), m.ordinal"),
                (and_expr, candidate_limit),
            ).fetchall(),
            weight=1.0,
        )

    if len(clean) < 3 and not conv_scores:
        _collect(
            db.execute(
                "SELECT m.source_id, m.ordinal, m.message_id, m.mapping_id, m.role, m.record, m.search_text, "
                "c.provider, c.conversation_id, c.title, c.imported_at "
                "FROM imported_messages m JOIN imported_conversations c ON c.id = m.source_id "
                "WHERE c.forgotten=0 AND instr(m.search_text, ?) > 0 "
                "ORDER BY c.imported_at DESC, m.ordinal LIMIT ?",
                (folded, candidate_limit),
            ).fetchall(),
            weight=1.0,
        )

    # Also match conversation titles directly.
    title_rows = db.execute(
        "SELECT id AS source_id, provider, conversation_id, title, imported_at "
        "FROM imported_conversations WHERE forgotten=0 AND instr(lower(title), ?) > 0 "
        "ORDER BY imported_at DESC, id LIMIT ?",
        (folded, candidate_limit),
    ).fetchall()
    for rank_idx, row in enumerate(title_rows, start=1):
        sid = row["source_id"]
        conv_meta.setdefault(sid, row)
        conv_scores[sid] = conv_scores.get(sid, 0.0) + 1.0 / (RRF_K + rank_idx)

    ranked_ids = sorted(
        conv_scores,
        key=lambda sid: (conv_scores[sid], conv_meta[sid]["imported_at"], sid),
        reverse=True,
    )
    hits: list[dict[str, Any]] = []
    for sid in ranked_ids:
        meta = conv_meta[sid]
        matches = []
        for row in sorted(conv_msgs.get(sid, []), key=lambda item: item["ordinal"]):
            text = searchable_text(json.loads(row["record"]))
            pos = row["search_text"].find(folded)
            if pos < 0 and tokens:
                for tok in tokens:
                    pos = row["search_text"].find(tok.casefold())
                    if pos >= 0:
                        break
            start = max(0, (pos if pos >= 0 else 0) - 120)
            matches.append({
                "line": row["ordinal"] + 1,
                "message_id": row["message_id"],
                "mapping_id": row["mapping_id"],
                "role": row["role"],
                "text": text[start:start + 500],
            })
        hits.append({
            "source_id": sid,
            "trace_id": meta["provider"] + ":" + meta["conversation_id"],
            "title": meta["title"],
            "kind": "imported_conversation",
            "matches": matches,
        })
    return hits


__all__ = [
    "FTS_INDEX_VERSION",
    "FTS_SCHEMA",
    "act_r_activation",
    "ensure_fts_indexes",
    "estimate_tokens",
    "search_imported_hybrid",
    "search_sources_hybrid",
]
