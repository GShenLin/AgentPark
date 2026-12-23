"""Exact-first, unique-fuzzy-fallback block matching and line-ending/BOM preservation."""
from __future__ import annotations

import re
import unicodedata

_SMART_QUOTES = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
})
_UNICODE_SPACES_RE = re.compile(r"[\u00a0\u2002-\u200a\u202f\u205f\u3000]")


def normalize_fuzzy_line(line: str) -> str:
    """Normalize cosmetic Unicode/trailing-whitespace differences without changing semantics."""
    normalized = unicodedata.normalize("NFKC", line).translate(_SMART_QUOTES)
    normalized = _UNICODE_SPACES_RE.sub(" ", normalized)
    return normalized.rstrip()


def split_text_preserving_format(text: str) -> tuple[list[str], bool, str, bool]:
    """Split text into logical lines while recording BOM, line ending (CRLF/LF), and trailing newline."""
    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    crlf_count = body.count("\r\n")
    lf_only_count = body.count("\n") - crlf_count
    newline = "\r\n" if crlf_count > 0 and crlf_count >= lf_only_count else "\n"
    trailing_newline = body.endswith(("\n", "\r"))
    return body.splitlines(), trailing_newline, newline, has_bom


def join_lines_preserving_format(
    lines: list[str],
    *,
    trailing_newline: bool = True,
    newline: str = "\n",
    has_bom: bool = False,
) -> str:
    prefix = "\ufeff" if has_bom else ""
    if not lines:
        return prefix
    text = newline.join(lines)
    if trailing_newline:
        text += newline
    return prefix + text


def find_block_with_fuzzy_fallback(
    lines: list[str],
    block: list[str],
    start: int,
) -> tuple[int | None, bool, bool]:
    """Locate `block` in `lines[start:]`.

    Returns `(position, used_fuzzy, ambiguous)`:
    - First tries exact match from `start`.
    - Falls back to normalized fuzzy matching ONLY if there is a strictly unique match
      across `lines[start:]` (never guesses when multiple fuzzy locations match).
    """
    if not block:
        return start, False, False
    n = len(block)
    last_start = len(lines) - n
    begin = max(0, start)
    if begin > last_start:
        return None, False, False

    for idx in range(begin, last_start + 1):
        if lines[idx:idx + n] == block:
            return idx, False, False

    fuzzy_block = [normalize_fuzzy_line(item) for item in block]
    fuzzy_lines = [normalize_fuzzy_line(item) for item in lines[begin:]]
    matches: list[int] = []
    for rel in range(len(fuzzy_lines) - n + 1):
        if fuzzy_lines[rel:rel + n] == fuzzy_block:
            matches.append(begin + rel)
            if len(matches) > 1:
                return None, True, True
    if len(matches) == 1:
        return matches[0], True, False
    return None, False, False


def _compact_key(line: str) -> str:
    return "".join(normalize_fuzzy_line(line).split())


def build_miss_hint(
    lines: list[str],
    old_block: list[str],
    new_block: list[str],
    *,
    max_lines: int = 12,
) -> str:
    """Return an actionable already-applied or closest-numbered-lines hint on hunk mismatch."""
    if new_block and new_block != old_block:
        pos, _, _ = find_block_with_fuzzy_fallback(lines, new_block, 0)
        if pos is not None:
            return f" Hint: target replacement appears already applied near line {pos + 1}."

    non_empty = [_compact_key(ln) for ln in old_block if _compact_key(ln)]
    if not non_empty or not lines:
        return ""
    needle_set = set(non_empty)
    line_keys = [_compact_key(ln) for ln in lines]
    win = max(1, min(len(old_block), max_lines))
    best_score = 0
    best_start = -1
    for i in range(len(lines)):
        end = min(len(lines), i + win)
        score = sum(1 for k in line_keys[i:end] if k and k in needle_set)
        if score > best_score:
            best_score = score
            best_start = i
    if best_score == 0 or best_start < 0:
        return ""
    pad_start = max(0, best_start - 2)
    pad_end = min(len(lines), pad_start + max_lines)
    snippet = "\n".join(f"  L{idx + 1}: {lines[idx][:160]}" for idx in range(pad_start, pad_end))
    return f"\nClosest lines in file (lines {pad_start + 1}-{pad_end}):\n{snippet}"


__all__ = [
    "build_miss_hint",
    "find_block_with_fuzzy_fallback",
    "join_lines_preserving_format",
    "normalize_fuzzy_line",
    "split_text_preserving_format",
]
