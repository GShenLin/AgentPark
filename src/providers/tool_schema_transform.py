"""Cross-provider JSON Schema transformation pipeline (Gemini, OpenAI/strict, Claude)."""
from __future__ import annotations

import copy
import re
from typing import Any

MAX_INLINED_SCHEMA_VALUES = 100_000
_LOOKAROUND_RE = re.compile(r"\(\?[=!<]")
_GEMINI_DROP_KEYS = frozenset({
    "$schema", "$defs", "definitions", "title", "examples", "discriminator",
    "default", "additionalProperties", "patternProperties", "exclusiveMinimum",
    "exclusiveMaximum", "const", "prefixItems", "$id", "$comment",
})
_OPENAI_STRICT_FOLD_KEYS = ("minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf")


def resolve_json_pointer(root: dict[str, Any], ref: str) -> dict[str, Any] | None:
    """Resolve an RFC 6901 local JSON pointer (#/$defs/Foo or #/properties/from)."""
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    current: Any = root
    for raw_seg in ref[2:].split("/"):
        seg = raw_seg.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and seg in current:
            current = current[seg]
        elif isinstance(current, list):
            try:
                current = current[int(seg)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return copy.deepcopy(current) if isinstance(current, dict) else None


def _append_desc_note(schema: dict[str, Any], note: str) -> None:
    if not note:
        return
    existing = str(schema.get("description") or "").strip()
    schema["description"] = f"{existing} ({note})" if existing else note


def _inline_refs(
    node: Any,
    root: dict[str, Any],
    *,
    stack: frozenset[str],
    budget: list[int],
) -> Any:
    if budget[0] <= 0:
        return node
    budget[0] -= 1
    if isinstance(node, list):
        return [_inline_refs(item, root, stack=stack, budget=budget) for item in node]
    if not isinstance(node, dict):
        return node

    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        if ref in stack:
            # Recursive schema cycle: break cleanly without infinite expansion.
            fallback = {k: v for k, v in node.items() if k != "$ref"}
            fallback.setdefault("type", "object")
            _append_desc_note(fallback, f"recursive ref: {ref}")
            return fallback
        target = resolve_json_pointer(root, ref)
        if target is not None:
            merged = dict(target)
            for k, v in node.items():
                if k != "$ref":
                    merged[k] = v
            return _inline_refs(merged, root, stack=stack | {ref}, budget=budget)

    return {
        k: _inline_refs(v, root, stack=stack, budget=budget)
        for k, v in node.items()
        if k not in {"$defs", "definitions"}
    }


def _simplify_nullable_union(variants: list[Any]) -> tuple[dict[str, Any] | None, bool]:
    non_null = [v for v in variants if not (isinstance(v, dict) and str(v.get("type") or "").lower() == "null")]
    has_null = len(non_null) < len(variants)
    if has_null and len(non_null) == 1 and isinstance(non_null[0], dict):
        merged = dict(non_null[0])
        return merged, True
    return None, has_null


def _infer_type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "string"


def _walk_gemini(node: Any) -> Any:
    if isinstance(node, list):
        return [_walk_gemini(item) for item in node]
    if not isinstance(node, dict):
        return node

    s = dict(node)
    # Flatten allOf into single object schema
    if isinstance(s.get("allOf"), list):
        merged: dict[str, Any] = {}
        req: list[str] = []
        props: dict[str, Any] = {}
        for part in s.pop("allOf"):
            if not isinstance(part, dict):
                continue
            part_norm = _walk_gemini(part)
            if isinstance(part_norm.get("properties"), dict):
                props.update(part_norm["properties"])
            if isinstance(part_norm.get("required"), list):
                for r in part_norm["required"]:
                    if r not in req:
                        req.append(r)
            for k, v in part_norm.items():
                if k not in {"properties", "required"}:
                    merged[k] = v
        for k, v in s.items():
            if k == "properties" and isinstance(v, dict):
                props.update(v)
            elif k == "required" and isinstance(v, list):
                for r in v:
                    if r not in req:
                        req.append(r)
            else:
                merged[k] = v
        if props:
            merged["properties"] = props
        if req:
            merged["required"] = req
        s = merged

    # Convert oneOf -> anyOf and collapse nullable unions
    if isinstance(s.get("oneOf"), list) and "anyOf" not in s:
        s["anyOf"] = s.pop("oneOf")
    if isinstance(s.get("anyOf"), list):
        collapsed, had_null = _simplify_nullable_union(s["anyOf"])
        if collapsed is not None:
            desc = s.get("description")
            s.pop("anyOf", None)
            collapsed.update({k: v for k, v in s.items() if k not in collapsed})
            if desc and not collapsed.get("description"):
                collapsed["description"] = desc
            collapsed["nullable"] = True
            s = collapsed
        else:
            s["anyOf"] = [_walk_gemini(v) for v in s["anyOf"] if not (isinstance(v, dict) and str(v.get("type") or "").lower() == "null")]
            if had_null:
                s["nullable"] = True

    # Handle JSON Schema 2020-12 type lists like ["string", "null"] (fixes active AttributeError crash!)
    raw_type = s.get("type")
    if isinstance(raw_type, list):
        non_null_types = [str(t).strip() for t in raw_type if str(t).strip().lower() != "null"]
        if len(non_null_types) < len(raw_type):
            s["nullable"] = True
        if len(non_null_types) == 1:
            s["type"] = non_null_types[0]
        elif len(non_null_types) > 1:
            s.pop("type", None)
            s["anyOf"] = [{"type": t.upper()} for t in non_null_types]
        else:
            s["type"] = "string"

    # Handle const -> enum or description note
    if "const" in s:
        val = s["const"]
        s.setdefault("type", _infer_type_name(val))
        if isinstance(val, str):
            s["enum"] = [val]
        else:
            _append_desc_note(s, f"must equal {val!r}")

    # Gemini rejects non-string enum values -> fold into description
    if isinstance(s.get("enum"), list):
        if not all(isinstance(v, str) for v in s["enum"]):
            vals = s.pop("enum")
            _append_desc_note(s, f"allowed values: {vals!r}")
            if "type" not in s and vals:
                s["type"] = _infer_type_name(vals[0])

    # Handle prefixItems tuples -> items + minItems/maxItems
    if isinstance(s.get("prefixItems"), list) and s["prefixItems"]:
        prefix = s["prefixItems"]
        s.setdefault("type", "array")
        s["minItems"] = len(prefix)
        s["maxItems"] = len(prefix)
        s["items"] = _walk_gemini(prefix[0]) if len(prefix) == 1 else {"anyOf": [_walk_gemini(x) for x in prefix]}

    # Preserve semantic constraints folded out of Gemini OpenAPI subset
    for note_key in ("format", "exclusiveMinimum", "exclusiveMaximum"):
        if note_key in s:
            _append_desc_note(s, f"{note_key}={s[note_key]!r}")
            if note_key == "format":
                s.pop("format", None)

    for drop_key in _GEMINI_DROP_KEYS:
        s.pop(drop_key, None)

    if isinstance(s.get("type"), str):
        s["type"] = s["type"].upper()
    if isinstance(s.get("properties"), dict):
        s["properties"] = {k: _walk_gemini(v) for k, v in s["properties"].items()}
    if isinstance(s.get("items"), dict):
        s["items"] = _walk_gemini(s["items"])
    if s.get("type") == "OBJECT" and "properties" not in s:
        s["properties"] = {}
    return s


def transform_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """Transform any JSON Schema (including 2020-12 MCP/Zod schemas) into Gemini-safe OpenAPI schema."""
    if not isinstance(schema, dict):
        return {}
    inlined = _inline_refs(schema, schema, stack=frozenset(), budget=[MAX_INLINED_SCHEMA_VALUES])
    return _walk_gemini(inlined)


def _walk_openai(node: Any, *, strict: bool) -> Any:
    if isinstance(node, list):
        return [_walk_openai(item, strict=strict) for item in node]
    if not isinstance(node, dict):
        return node

    s = dict(node)
    s.pop("$schema", None)
    s.pop("discriminator", None)

    # OpenAI rejects $ref with sibling keywords (e.g. description) -> wrap in anyOf
    if "$ref" in s and len(s) > 1:
        ref_val = s.pop("$ref")
        s["anyOf"] = [{"$ref": ref_val}]

    if strict and isinstance(s.get("oneOf"), list) and "anyOf" not in s:
        s["anyOf"] = s.pop("oneOf")

    if strict:
        for k in _OPENAI_STRICT_FOLD_KEYS:
            if k in s:
                _append_desc_note(s, f"{k}={s.pop(k)!r}")
        pat = s.get("pattern")
        if isinstance(pat, str) and _LOOKAROUND_RE.search(pat):
            _append_desc_note(s, f"pattern={s.pop('pattern')!r}")

    if isinstance(s.get("properties"), dict):
        orig_required = set(s.get("required") or [])
        new_props: dict[str, Any] = {}
        for k, v in s["properties"].items():
            child = _walk_openai(v, strict=strict)
            if strict and k not in orig_required and isinstance(child, dict):
                if child.get("type") != "null" and not (
                    isinstance(child.get("anyOf"), list)
                    and any(isinstance(a, dict) and a.get("type") == "null" for a in child["anyOf"])
                ):
                    child = {"anyOf": [child, {"type": "null"}]}
            new_props[k] = child
        s["properties"] = new_props
        if strict:
            s["required"] = list(new_props.keys())
            s["additionalProperties"] = False

    if s.get("type") == "object":
        s.setdefault("properties", {})
        if strict:
            s.setdefault("required", list(s["properties"].keys()))
            s["additionalProperties"] = False

    if isinstance(s.get("items"), dict):
        s["items"] = _walk_openai(s["items"], strict=strict)
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(s.get(key), list):
            s[key] = [_walk_openai(item, strict=strict) for item in s[key]]
    return s


def transform_schema_for_openai(schema: dict[str, Any], *, strict: bool = False) -> dict[str, Any]:
    """Normalize JSON Schema for OpenAI Chat/Responses (with optional strict mode)."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    inlined = _inline_refs(schema, schema, stack=frozenset(), budget=[MAX_INLINED_SCHEMA_VALUES])
    return _walk_openai(inlined, strict=strict)


def transform_schema_for_claude(schema: dict[str, Any]) -> dict[str, Any]:
    """Normalize JSON Schema for Anthropic Claude Messages tool input_schema."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    inlined = _inline_refs(schema, schema, stack=frozenset(), budget=[MAX_INLINED_SCHEMA_VALUES])
    return _walk_openai(inlined, strict=False)


__all__ = [
    "MAX_INLINED_SCHEMA_VALUES",
    "resolve_json_pointer",
    "transform_schema_for_claude",
    "transform_schema_for_gemini",
    "transform_schema_for_openai",
]
