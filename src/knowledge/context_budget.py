"""Zero-LLM breadth-first-then-depth context budgeter and cross-turn recall ledger."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import re
from typing import Any

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_TOKEN_RE = re.compile(r"[0-9A-Za-z_]+|[\u4e00-\u9fff]+")
_TIER_ORDER = ("full", "overview", "abstract", "ref")


def estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def _query_terms(query: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for part in _TOKEN_RE.findall(query):
        low = part.casefold()
        if low not in seen:
            seen.add(low)
            out.append(low)
    return out


def render_chunk_tier(text: str, tier: str, *, query: str = "", terms: list[str] | None = None) -> str:
    """Deterministically project chunk text to full / overview / abstract / ref with 0 LLM calls."""
    if tier == "full":
        return text
    if tier == "ref" or not text.strip():
        return ""
    search_terms = _query_terms(query) if terms is None else terms
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""

    headings = [ln for ln in lines if _HEADING_RE.match(ln)][:8]
    matched: list[str] = []
    if search_terms:
        scored = []
        for idx, ln in enumerate(lines):
            low = ln.casefold()
            hits = sum(1 for tok in search_terms if tok in low)
            if hits:
                scored.append((-hits, idx, ln))
        scored.sort()
        matched = [ln for _, _, ln in scored[:3]]

    if tier == "abstract":
        head = headings[0][:100] if headings else ""
        snippet = (matched[0] if matched else lines[0])[:160]
        if head and head not in snippet:
            return f"{head} | {snippet}"[:180]
        return snippet

    # tier == "overview": headings + best matching lines (or opening lines), bounded cleanly.
    chosen: list[str] = []
    seen_lines: set[str] = set()
    for ln in (*headings[:4], *(matched or lines[:3])):
        if ln not in seen_lines:
            seen_lines.add(ln)
            chosen.append(ln[:220])
        if sum(len(x) + 1 for x in chosen) >= 420:
            break
    rendered = "\n".join(chosen)
    return rendered[:460]


class RecallLedger:
    """Bounded per-session recall ledger that cools recently served chunks across turns."""

    def __init__(self, *, cooldown_turns: int = 3, max_entries: int = 500) -> None:
        if cooldown_turns < 0 or max_entries < 1:
            raise ValueError("cooldown_turns must be >= 0 and max_entries >= 1")
        self.cooldown_turns = cooldown_turns
        self.max_entries = max_entries
        self._turn = 0
        self._served: OrderedDict[str, int] = OrderedDict()

    def advance_turn(self) -> int:
        self._turn += 1
        return self._turn

    def is_cooled(self, key: str) -> bool:
        if self.cooldown_turns == 0:
            return False
        last = self._served.get(key)
        if last is None:
            return False
        return (self._turn - last) < self.cooldown_turns

    def mark_served(self, key: str, tier: str) -> None:
        if tier not in {"full", "overview"}:
            return
        self._served[key] = self._turn
        self._served.move_to_end(key)
        while len(self._served) > self.max_entries:
            self._served.popitem(last=False)


def apply_context_budget(
    hits: list[dict[str, Any]],
    *,
    query: str,
    max_tokens: int,
    recall_ledger: RecallLedger | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Breadth-first-then-depth tiered packing: preserve broad visibility, then deepen top hits."""
    if not hits:
        return [], {
            "max_tokens": max_tokens, "used_tokens": 0, "full_tokens": 0,
            "saved_ratio": 0.0, "tiers": {},
        }
    terms = _query_terms(query)
    n = len(hits)
    per_entry_cap = max(32, (max_tokens // n) * 2)

    rendered_cache: list[dict[str, tuple[str, int]]] = []
    full_tokens_total = 0
    for hit in hits:
        raw = str(hit.get("text") or "")
        full_tok = estimate_tokens(raw)
        full_tokens_total += full_tok
        tier_map: dict[str, tuple[str, int]] = {"full": (raw, full_tok)}
        for tier in ("overview", "abstract", "ref"):
            body = render_chunk_tier(raw, tier, terms=terms)
            tier_map[tier] = (body, estimate_tokens(body))
        rendered_cache.append(tier_map)

    chosen_tiers: list[str] = ["ref"] * n
    cooled_flags: list[bool] = [False] * n
    used = 0
    seen_hashes: set[str] = set()

    # Pass 1 (Breadth): fit every candidate within per_entry_cap and total max_tokens.
    for idx, hit in enumerate(hits):
        key = str(hit.get("chunk_id") or hit.get("source_id") or idx)
        if recall_ledger is not None and recall_ledger.is_cooled(key):
            cooled_flags[idx] = True
            chosen_tiers[idx] = "ref"
            continue
        for tier in _TIER_ORDER:
            body, tok = rendered_cache[idx][tier]
            if tier != "ref":
                if tok > per_entry_cap or used + tok > max_tokens:
                    continue
                digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                if digest in seen_hashes:
                    continue
                seen_hashes.add(digest)
            chosen_tiers[idx] = tier
            used += tok
            break

    # Pass 2 (Depth): spend remaining budget upgrading highest-ranked non-cooled hits.
    for target_tier in ("overview", "full"):
        for idx, hit in enumerate(hits):
            if cooled_flags[idx]:
                continue
            current = chosen_tiers[idx]
            if _TIER_ORDER.index(current) <= _TIER_ORDER.index(target_tier):
                continue
            cur_tok = rendered_cache[idx][current][1]
            new_body, new_tok = rendered_cache[idx][target_tier]
            delta = new_tok - cur_tok
            if used + delta > max_tokens:
                continue
            digest = hashlib.sha256(new_body.encode("utf-8")).hexdigest()
            if digest in seen_hashes and new_body != rendered_cache[idx][current][0]:
                continue
            seen_hashes.add(digest)
            chosen_tiers[idx] = target_tier
            used += delta

    tier_counts: dict[str, int] = {}
    packed: list[dict[str, Any]] = []
    for idx, hit in enumerate(hits):
        tier = chosen_tiers[idx]
        tier_counts[tier] = tier_counts.get(tier, 0) + 1
        body, tok = rendered_cache[idx][tier]
        key = str(hit.get("chunk_id") or hit.get("source_id") or idx)
        if recall_ledger is not None and not cooled_flags[idx]:
            recall_ledger.mark_served(key, tier)
        entry = {
            **hit,
            "text": body,
            "tier": tier,
            "est_tokens": tok,
            "full_est_tokens": rendered_cache[idx]["full"][1],
        }
        if cooled_flags[idx]:
            entry["cooled"] = True
        packed.append(entry)

    saved_ratio = round(max(0.0, 1.0 - (used / full_tokens_total)), 3) if full_tokens_total > 0 else 0.0
    summary = {
        "max_tokens": max_tokens,
        "used_tokens": used,
        "full_tokens": full_tokens_total,
        "saved_ratio": saved_ratio,
        "tiers": tier_counts,
    }
    return packed, summary


__all__ = [
    "RecallLedger",
    "apply_context_budget",
    "estimate_tokens",
    "render_chunk_tier",
]
