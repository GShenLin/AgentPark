from __future__ import annotations

import json
import re
import time

from .fts_index import estimate_tokens, search_imported_hybrid, search_sources_hybrid
from .store import MemoryStore
from src.conversation_import.store import ImportedConversations
from src.permissions.threat_scanner import sanitize_for_prompt

_HEX64_RE = re.compile(r"[a-f0-9]{64}")
MAX_WRITE_FAILURES_PER_TURN = 3


def _validate_source_id(source_id: object) -> str:
    if not isinstance(source_id, str) or not _HEX64_RE.fullmatch(source_id):
        raise ValueError("source_id must be the complete 64-character hex id, without memory: prefix")
    return source_id


class MemoryReader:
    def __init__(self, store: MemoryStore, max_unused_days: int = 30):
        self.store, self.max_unused_days = store, max_unused_days
        self._frozen_summary: str | None = None
        self._write_failures: int = 0

    def refresh(self, *, force: bool = False):
        self.store.sync_if_changed(force=force)

    def summary(self) -> str:
        self.refresh()
        return self.published_summary()

    def frozen_summary(self) -> str:
        """Return a prompt-cache-invariant, threat-sanitized summary frozen at first session read."""
        if self._frozen_summary is None:
            self._frozen_summary = sanitize_for_prompt(self.published_summary(), scope="strict")
        return self._frozen_summary

    def reset_write_failures(self) -> None:
        self._write_failures = 0

    def record_write_failure(self) -> bool:
        """Increment failure counter; return True once the per-turn circuit breaker trips."""
        self._write_failures += 1
        return self._write_failures >= MAX_WRITE_FAILURES_PER_TURN

    @property
    def write_circuit_open(self) -> bool:
        return self._write_failures >= MAX_WRITE_FAILURES_PER_TURN

    def published_summary(self) -> str:
        """Read the last valid publication without re-indexing conversation files."""
        publication = self.store.publication()
        if not publication:
            return ""
        with self.store.connect() as db:
            active = {r["id"] for r in db.execute("SELECT id FROM sources WHERE COALESCE(last_used,updated_at)>=?",
                                                 (time.time() - self.max_unused_days * 86400,))}
        if not set(publication["manifest"]["sources"]) <= active:
            self.store.invalidate()
            return ""
        return publication["summary"]

    def search(self, query: str, limit: int = 10, offset: int = 0) -> dict:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("limit must be an integer between 1 and 20")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be >= 0")
        self.refresh()
        cutoff = time.time() - self.max_unused_days * 86400
        with self.store.connect() as db:
            imported_hits = search_imported_hybrid(db, query, candidate_limit=max(200, offset + limit * 10))
            source_hits = search_sources_hybrid(db, query, cutoff=cutoff, candidate_limit=max(100, offset + limit * 5))
        hits = imported_hits + source_hits
        end = offset + limit
        return {"matches": hits[offset:end], "total": len(hits), "truncated": len(hits) > end,
                "next_offset": end if len(hits) > end else None}

    def timeline(self, anchor_source_id: str, before: int = 3, after: int = 3) -> dict:
        """Return compact chronological neighbors around an extracted memory source."""
        anchor_id = _validate_source_id(anchor_source_id)
        if type(before) is not int or not 0 <= before <= 10 or type(after) is not int or not 0 <= after <= 10:
            raise ValueError("before and after must be integers between 0 and 10")
        self.refresh()
        cutoff = time.time() - self.max_unused_days * 86400
        with self.store.connect() as db:
            anchor = db.execute(
                """SELECT id, trace_id, slug, summary, updated_at, last_used FROM sources
                   WHERE id=? AND status='succeeded' AND COALESCE(last_used,updated_at)>=?
                   AND id NOT IN (SELECT id FROM suppressed)""",
                (anchor_id, cutoff),
            ).fetchone()
            if anchor is None:
                raise ValueError("memory source does not exist in this node")
            prev_rows = db.execute(
                """SELECT id, trace_id, slug, summary, updated_at FROM sources
                   WHERE status='succeeded' AND COALESCE(last_used,updated_at)>=?
                   AND id NOT IN (SELECT id FROM suppressed)
                   AND (updated_at < ? OR (updated_at = ? AND id < ?))
                   ORDER BY updated_at DESC, id DESC LIMIT ?""",
                (cutoff, anchor["updated_at"], anchor["updated_at"], anchor_id, before),
            ).fetchall()
            next_rows = db.execute(
                """SELECT id, trace_id, slug, summary, updated_at FROM sources
                   WHERE status='succeeded' AND COALESCE(last_used,updated_at)>=?
                   AND id NOT IN (SELECT id FROM suppressed)
                   AND (updated_at > ? OR (updated_at = ? AND id > ?))
                   ORDER BY updated_at ASC, id ASC LIMIT ?""",
                (cutoff, anchor["updated_at"], anchor["updated_at"], anchor_id, after),
            ).fetchall()
        ordered = list(reversed(prev_rows)) + [anchor] + list(next_rows)
        entries = []
        for row in ordered:
            summary = row["summary"] or ""
            first_line = next((ln.strip() for ln in summary.splitlines() if ln.strip()), "")
            entries.append({
                "source_id": row["id"],
                "trace_id": row["trace_id"],
                "slug": row["slug"],
                "updated_at": row["updated_at"],
                "est_tokens": estimate_tokens(summary),
                "preview": first_line[:240],
                "is_anchor": row["id"] == anchor_id,
            })
        return {"anchor_source_id": anchor_id, "entries": entries}

    def read(self, source_id: str, offset: int = 0, limit: int = 6000, evidence: bool = False) -> dict:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 12000:
            raise ValueError("offset must be >=0; limit must be 1..12000 characters")
        if type(evidence) is not bool:
            raise ValueError("evidence must be boolean")
        _validate_source_id(source_id)
        imported = ImportedConversations(self.store).read(source_id, offset, limit, evidence)
        if imported is not None:
            return imported
        self.refresh()
        row = self.store.source(source_id, cutoff=time.time() - self.max_unused_days * 86400)
        text = json.dumps(json.loads(row["payload"]), ensure_ascii=False, indent=2) if evidence else row["summary"]
        if offset > len(text):
            raise ValueError("offset exceeds source length")
        end = min(offset + limit, len(text))
        return {"source_id": source_id, "trace_id": row["trace_id"], "source_fingerprint": row["fingerprint"],
                "content": text[offset:end], "next_offset": end if end < len(text) else None,
                "evidence": evidence, "status": row["status"]}

    def read_batch(self, source_ids: list[str], *, limit: int = 12000, evidence: bool = False) -> dict:
        """Batch-read multiple memories under one shared character budget."""
        if not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 20:
            raise ValueError("source_ids must be a list of 1..20 complete 64-character hex ids")
        if type(limit) is not int or not 1 <= limit <= 24000:
            raise ValueError("limit must be 1..24000 characters")
        if type(evidence) is not bool:
            raise ValueError("evidence must be boolean")
        seen: set[str] = set()
        unique_ids = []
        for sid in source_ids:
            clean = _validate_source_id(sid)
            if clean not in seen:
                seen.add(clean)
                unique_ids.append(clean)
        self.refresh()
        items, errors = [], []
        remaining = limit
        for sid in unique_ids:
            if remaining <= 0:
                break
            per_limit = min(remaining, 12000)
            try:
                item = self.read(sid, offset=0, limit=per_limit, evidence=evidence)
            except ValueError as exc:
                errors.append({"source_id": sid, "error": str(exc)})
                continue
            remaining -= len(item.get("content", ""))
            items.append(item)
        return {"items": items, "errors": errors, "truncated": len(items) + len(errors) < len(unique_ids)}
