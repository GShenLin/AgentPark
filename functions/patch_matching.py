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


__all__ = [
    "find_block_with_fuzzy_fallback",
    "join_lines_preserving_format",
    "normalize_fuzzy_line",
    "split_text_preserving_format",
]
