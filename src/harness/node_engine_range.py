"""Pure SemVer range matcher for npm package engines.node constraints."""
from __future__ import annotations

import json
import re

_VERSION_PART_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_COMPARATOR_RE = re.compile(r"^(>=|<=|>|<|=|\^|~)?\s*(.+)$")
_REQUIRED_ENGINE_RE = re.compile(r"Required:\s*(\{[^\r\n]+\})")


def _parse_version_tuple(raw: str) -> tuple[int, int, int]:
    match = _VERSION_PART_RE.fullmatch(raw.strip())
    if not match:
        raise ValueError(f"Invalid Node.js version: {raw!r}")
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return major, minor, patch


def _parse_partial(raw: str) -> tuple[int | None, int | None, int | None] | None:
    cleaned = raw.strip().lstrip("vV")
    if not cleaned or cleaned in {"*", "x", "X"}:
        return (None, None, None)
    # Strip prerelease/build suffix for comparator bounds.
    cleaned = cleaned.split("+", 1)[0].split("-", 1)[0]
    parts = cleaned.split(".")
    if len(parts) > 3:
        return None
    nums: list[int | None] = []
    for part in parts:
        if part in {"*", "x", "X"}:
            nums.append(None)
        elif part.isascii() and part.isdigit():
            nums.append(int(part))
        else:
            return None
    while len(nums) < 3:
        nums.append(None)
    return (nums[0], nums[1], nums[2])


def _match_comparator(actual: tuple[int, int, int], token: str) -> bool:
    match = _COMPARATOR_RE.fullmatch(token.strip())
    if not match:
        return False
    op = match.group(1) or "="
    partial = _parse_partial(match.group(2))
    if partial is None:
        return False
    major, minor, patch = partial
    if major is None:
        return True
    low = (major, minor or 0, patch or 0)

    if op == ">=":
        return actual >= low
    if op == ">":
        if minor is None:
            return actual >= (major + 1, 0, 0)
        if patch is None:
            return actual >= (major, minor + 1, 0)
        return actual > low
    if op == "<=":
        if minor is None:
            return actual < (major + 1, 0, 0)
        if patch is None:
            return actual < (major, minor + 1, 0)
        return actual <= low
    if op == "<":
        return actual < low
    if op == "=":
        if minor is None:
            return actual[0] == major
        if patch is None:
            return actual[0] == major and actual[1] == minor
        return actual == low
    if op == "^":
        if major > 0:
            upper = (major + 1, 0, 0)
        elif minor is not None and minor > 0:
            upper = (0, minor + 1, 0)
        elif patch is not None:
            upper = (0, 0, patch + 1)
        elif minor is not None:
            upper = (0, 1, 0)
        else:
            upper = (1, 0, 0)
        return low <= actual < upper
    if op == "~":
        upper = (major + 1, 0, 0) if minor is None else (major, minor + 1, 0)
        return low <= actual < upper
    return False


def _match_and_clause(actual: tuple[int, int, int], clause: str) -> bool:
    text = clause.strip()
    if not text:
        return True
    if " - " in text:
        left, right = text.split(" - ", 1)
        return _match_comparator(actual, f">={left.strip()}") and _match_comparator(actual, f"<={right.strip()}")
    # Normalize operator spacing like ">= 24.0.0" -> ">=24.0.0".
    normalized = re.sub(r"(>=|<=|>|<|=|\^|~)\s+", r"\1", text)
    tokens = normalized.split()
    return bool(tokens) and all(_match_comparator(actual, token) for token in tokens)


def node_version_satisfies(version: str, range_spec: str) -> bool:
    """Return True if a concrete Node.js version satisfies an npm engines.node range."""
    spec = str(range_spec or "").strip()
    if not spec:
        return True
    actual = _parse_version_tuple(version)
    return any(_match_and_clause(actual, clause) for clause in spec.split("||"))


def extract_required_node_engine(error_text: str) -> str:
    """Extract the required Node.js engine range from an npm EBADENGINE error message."""
    text = str(error_text or "")
    if "EBADENGINE" not in text:
        return ""
    match = _REQUIRED_ENGINE_RE.search(text)
    if not match:
        return ""
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return ""
    node_range = payload.get("node") if isinstance(payload, dict) else None
    return node_range.strip() if isinstance(node_range, str) else ""


__all__ = ["extract_required_node_engine", "node_version_satisfies"]
