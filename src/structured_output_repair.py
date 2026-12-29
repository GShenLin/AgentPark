"""Single-attempt local structured output repair without extra model turns."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import re
from typing import Generic, TypeVar

T = TypeVar("T")

_FENCE_OPEN_RE = re.compile(r"(?:^|\n)[ \t]*```[a-zA-Z0-9_-]*[ \t]*\r?\n")
_FENCE_CLOSE_RE = re.compile(r"[ \t]*\r?\n[ \t]*```[ \t]*(?=\r?\n|$)")
_JSON_STRUCTURAL_CHARS = frozenset("{}[]")


class StructuredOutputParseError(ValueError):
    """Raised when structured output fails strict validation and local single repair."""

    def __init__(
        self,
        original_raw: str,
        original_error: Exception,
        repair_attempted: bool = False,
        repair_error: Exception | None = None,
    ) -> None:
        self.original_raw = str(original_raw)
        self.original_error = original_error
        self.repair_attempted = bool(repair_attempted)
        self.repair_error = repair_error
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        base = f"Structured output parse failed: {type(self.original_error).__name__}: {self.original_error}"
        if not self.repair_attempted:
            return base
        if self.repair_error is not None:
            return (
                f"{base}; single local repair failed: "
                f"{type(self.repair_error).__name__}: {self.repair_error}"
            )
        return f"{base}; single local repair found no unambiguous JSON payload"

    def __str__(self) -> str:
        return self._format_message()

    def __reduce__(self) -> tuple[type[StructuredOutputParseError], tuple[object, ...]]:
        return (
            self.__class__,
            (self.original_raw, self.original_error, self.repair_attempted, self.repair_error),
        )


@dataclass(frozen=True)
class StructuredRepairResult(Generic[T]):
    """Validated structured output value alongside whether local repair was used."""

    value: T
    repaired: bool
    original_raw: str


def _contains_structural_json(text: str) -> bool:
    return any(ch in _JSON_STRUCTURAL_CHARS for ch in text)


def _extract_single_fenced_json(text: str) -> str | None:
    decoder = json.JSONDecoder()
    candidates: list[tuple[str, int, int]] = []
    pos = 0
    while True:
        open_match = _FENCE_OPEN_RE.search(text, pos)
        if open_match is None:
            break
        content_start = open_match.end()
        ws = content_start
        while ws < len(text) and text[ws] in " \t\r\n":
            ws += 1
        if ws < len(text) and text[ws] in "{[":
            try:
                parsed, json_end = decoder.raw_decode(text, ws)
            except json.JSONDecodeError:
                parsed = None
                json_end = -1
            if isinstance(parsed, (dict, list)):
                close_match = _FENCE_CLOSE_RE.match(text, json_end)
                if close_match is not None:
                    candidates.append((text[ws:json_end], open_match.start(), close_match.end()))
                    pos = close_match.end()
                    continue
        pos = content_start
    if len(candidates) != 1:
        return None
    body, start, end = candidates[0]
    outside = text[:start] + text[end:]
    if _contains_structural_json(outside):
        return None
    return body


def _extract_single_prose_wrapped_json(text: str) -> str | None:
    decoder = json.JSONDecoder()
    candidates: list[tuple[int, int, str]] = []
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in "{[":
            try:
                parsed, end = decoder.raw_decode(text, index)
            except json.JSONDecodeError:
                # An unclosed or malformed outer JSON structure makes extracting any
                # nested sub-object unsafe because it would silently drop outer fields.
                return None
            if isinstance(parsed, (dict, list)):
                candidates.append((index, end, text[index:end]))
                if len(candidates) > 1:
                    return None
                index = end
                continue
        index += 1
    if len(candidates) != 1:
        return None
    start, end, body = candidates[0]
    if _contains_structural_json(text[:start]) or _contains_structural_json(text[end:]):
        return None
    return body


def default_json_repair(raw_text: str, error: Exception) -> str | None:
    """Strictly bounded local JSON unwrap: strip code fences or unambiguous outer prose.

    Never mutates JSON fields, never guesses missing values, and returns ``None``
    whenever multiple candidates or truncated/malformed JSON make extraction ambiguous.
    """
    if not isinstance(raw_text, str):
        return None
    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        return None
    if not isinstance(error, json.JSONDecodeError):
        try:
            json.loads(cleaned)
            return None
        except json.JSONDecodeError:
            pass

    fenced = _extract_single_fenced_json(cleaned)
    if fenced is not None:
        return fenced if fenced != raw_text else None

    if "```" in cleaned:
        return None

    unwrapped = _extract_single_prose_wrapped_json(cleaned)
    if unwrapped is not None and unwrapped != raw_text:
        return unwrapped
    return None


def parse_or_repair_once(
    raw_text: str,
    validator: Callable[[str], T],
    *,
    repair_fn: Callable[[str, Exception], str | None] | None = default_json_repair,
) -> StructuredRepairResult[T]:
    """Validate raw text strictly, attempting at most one local repair on failure."""
    try:
        return StructuredRepairResult(value=validator(raw_text), repaired=False, original_raw=raw_text)
    except Exception as original_error:
        if repair_fn is None:
            raise StructuredOutputParseError(
                raw_text,
                original_error,
                repair_attempted=False,
                repair_error=None,
            ) from original_error
        try:
            repaired_candidate = repair_fn(raw_text, original_error)
        except Exception as repair_error:
            raise StructuredOutputParseError(
                raw_text,
                original_error,
                repair_attempted=True,
                repair_error=repair_error,
            ) from repair_error
        if not isinstance(repaired_candidate, str) or repaired_candidate == raw_text:
            raise StructuredOutputParseError(
                raw_text,
                original_error,
                repair_attempted=True,
                repair_error=None,
            ) from original_error
        try:
            validated = validator(repaired_candidate)
        except Exception as repair_error:
            raise StructuredOutputParseError(
                raw_text,
                original_error,
                repair_attempted=True,
                repair_error=repair_error,
            ) from repair_error
        return StructuredRepairResult(value=validated, repaired=True, original_raw=raw_text)


__all__ = [
    "StructuredOutputParseError",
    "StructuredRepairResult",
    "default_json_repair",
    "parse_or_repair_once",
]
