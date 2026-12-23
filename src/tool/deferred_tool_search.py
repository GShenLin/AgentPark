"""Deferred MCP tool schema discovery (tool_search) with bounded-width regex and catalog-hash promotion."""
from __future__ import annotations

import hashlib
import json
import re
import re._parser as _sre_parse
from typing import Any

DEFERRED_MCP_TOOL_THRESHOLD = 12
MAX_REGEX_PATTERN_CHARS = 256
MAX_REGEX_MATCH_WIDTH = 4096
DEFAULT_SEARCH_LIMIT = 8
MAX_SEARCH_LIMIT = 20

TOOL_SEARCH_DECLARATION: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "tool_search",
        "description": (
            "Search and activate deferred MCP tool schemas on demand before calling them. "
            "Use 'select:name1,name2' for exact names, keywords like 'slack message', or 'regex:pattern'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Query string: 'select:a,b', space-separated keywords, or 'regex:<bounded_pattern>'.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum matching tools to promote (1-20, default 8).",
                    "default": DEFAULT_SEARCH_LIMIT,
                },
            },
            "required": ["query"],
        },
    },
}


def _compile_safe_regex(pattern: str) -> re.Pattern[str]:
    if not pattern or len(pattern) > MAX_REGEX_PATTERN_CHARS:
        raise ValueError(f"Regex pattern must be 1..{MAX_REGEX_PATTERN_CHARS} chars.")
    parsed = _sre_parse.parse(pattern)
    _min_w, max_w = parsed.getwidth()
    if max_w > MAX_REGEX_MATCH_WIDTH:
        raise ValueError(
            f"Regex pattern has unbounded/excessive match width ({max_w} > {MAX_REGEX_MATCH_WIDTH}); use bounded quantifiers."
        )
    return re.compile(pattern, re.IGNORECASE)


def _decl_name(declaration: dict[str, Any]) -> str:
    fn = declaration.get("function")
    if isinstance(fn, dict):
        return str(fn.get("name") or "").strip()
    return str(declaration.get("name") or "").strip()


def _decl_description(declaration: dict[str, Any]) -> str:
    fn = declaration.get("function")
    if isinstance(fn, dict):
        return str(fn.get("description") or "")
    return str(declaration.get("description") or "")


class DeferredToolRegistry:
    """Holds deferred tool JSON schemas off-wire until promoted by tool_search."""

    def __init__(self, declarations: dict[str, dict[str, Any]] | None = None) -> None:
        self._declarations: dict[str, dict[str, Any]] = dict(declarations or {})
        self._promoted: set[str] = set()
        self._catalog_hash = self._compute_hash()

    def _compute_hash(self) -> str:
        joined = "\n".join(sorted(self._declarations.keys())).encode("utf-8")
        return hashlib.sha256(joined).hexdigest()[:16]

    @property
    def catalog_hash(self) -> str:
        return self._catalog_hash

    @property
    def deferred_names(self) -> list[str]:
        return sorted(self._declarations.keys())

    @property
    def promoted_names(self) -> list[str]:
        return sorted(self._promoted)

    def add(self, declaration: dict[str, Any]) -> str:
        name = _decl_name(declaration)
        if not name:
            raise ValueError("Deferred tool declaration requires a function name.")
        self._declarations[name] = declaration
        new_hash = self._compute_hash()
        if new_hash != self._catalog_hash:
            self._catalog_hash = new_hash
            self._promoted.intersection_update(self._declarations.keys())
        return name

    def render_catalog_hint(self) -> str:
        """Compact, KV-cache-stable list of deferred tool names (no JSON parameter schemas)."""
        if not self._declarations:
            return ""
        names = "\n".join(f"- {name}" for name in self.deferred_names)
        return (
            "<available_deferred_tools>\n"
            "The following MCP tools are deferred to save context tokens. "
            "Call tool_search(query='select:<name>') or tool_search(query='<keywords>') to load their schemas:\n"
            f"{names}\n"
            "</available_deferred_tools>"
        )

    def search(self, query: str, *, max_results: int = DEFAULT_SEARCH_LIMIT) -> tuple[list[dict[str, Any]], list[str]]:
        limit = max(1, min(int(max_results or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
        raw = str(query or "").strip()
        if not raw:
            return [], []

        matched_names: list[str] = []
        if raw.lower().startswith("select:"):
            wanted = [part.strip() for part in raw[7:].split(",") if part.strip()]
            for name in wanted:
                if name in self._declarations and name not in matched_names:
                    matched_names.append(name)
        elif raw.lower().startswith("regex:"):
            rx = _compile_safe_regex(raw[6:].strip())
            for name in self.deferred_names:
                desc = _decl_description(self._declarations[name])
                if rx.search(name) or rx.search(desc):
                    matched_names.append(name)
        else:
            q_text = raw[9:].strip() if raw.lower().startswith("keywords:") else raw
            terms = [tok.lower() for tok in re.split(r"[\s,]+", q_text) if tok.strip()]
            scored: list[tuple[int, str]] = []
            for name in self.deferred_names:
                name_low = name.lower()
                desc_low = _decl_description(self._declarations[name]).lower()
                score = 0
                for term in terms:
                    if term in name_low:
                        score += 3
                    if term in desc_low:
                        score += 1
                if score > 0:
                    scored.append((score, name))
            scored.sort(key=lambda item: (-item[0], item[1]))
            matched_names = [name for _, name in scored]

        selected = matched_names[:limit]
        self._promoted.update(selected)
        return [self._declarations[name] for name in selected], selected


def bind_deferred_tool_search(agent: object, registry: DeferredToolRegistry) -> None:
    """Register tool_search on agent.tools and expose the compact catalog hint."""
    tools = getattr(agent, "tools", None)
    if tools is None:
        return

    def _tool_search(query: str, max_results: int = DEFAULT_SEARCH_LIMIT) -> str:
        try:
            decls, names = registry.search(query, max_results=max_results)
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)
        promote = getattr(tools, "promote_deferred_tools", None)
        newly_added = promote(names) if callable(promote) else []
        if newly_added:
            setattr(agent, "_agentpark_tool_registry_changed", True)
        return json.dumps(
            {
                "status": "success",
                "catalog_hash": registry.catalog_hash,
                "matched": names,
                "newly_promoted": newly_added,
                "schemas": [
                    {"name": _decl_name(d), "description": _decl_description(d)}
                    for d in decls
                ],
            },
            ensure_ascii=False,
        )

    if "tool_search" not in tools.function_map:
        tools.register_external_tool(TOOL_SEARCH_DECLARATION, _tool_search)
    setattr(agent, "_agentpark_deferred_tools", registry)


__all__ = [
    "DEFERRED_MCP_TOOL_THRESHOLD",
    "DeferredToolRegistry",
    "MAX_REGEX_MATCH_WIDTH",
    "MAX_REGEX_PATTERN_CHARS",
    "TOOL_SEARCH_DECLARATION",
    "bind_deferred_tool_search",
]
