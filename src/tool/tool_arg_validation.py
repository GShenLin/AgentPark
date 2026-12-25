"""JSON-Schema tool argument validation, double-encoded JSON coercion, Rust regex & ModelRetry tracking."""
from __future__ import annotations

from functools import lru_cache
import json
import math
import threading
from typing import Any

from jsonschema import Draft202012Validator, validators as js_validators
from jsonschema.exceptions import best_match
from pydantic_core import SchemaValidator, core_schema
from referencing import Registry

DEFAULT_MAX_TOOL_RETRIES = 3
MAX_REPORTED_VALIDATION_ERRORS = 6


class ToolRetryableError(ValueError):
    """Raised by a tool or validator to return compact self-correction feedback to the LLM (ModelRetry)."""


def _check_finite_numbers(value: Any, path: str = "$") -> str | None:
    if isinstance(value, float) and not math.isfinite(value):
        return f"{path}: non-finite float ({value}) is not allowed in JSON tool arguments"
    if isinstance(value, dict):
        for k, v in value.items():
            err = _check_finite_numbers(v, f"{path}.{k}")
            if err:
                return err
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            err = _check_finite_numbers(item, f"{path}[{idx}]")
            if err:
                return err
    return None


def _expects_container_type(prop_schema: object) -> tuple[bool, bool]:
    """Return (expects_object, expects_array) for a property schema."""
    if not isinstance(prop_schema, dict):
        return False, False
    types: set[str] = set()
    t = prop_schema.get("type")
    if isinstance(t, str):
        types.add(t.lower())
    elif isinstance(t, list):
        types.update(str(x).lower() for x in t)
    for key in ("anyOf", "oneOf"):
        variants = prop_schema.get(key)
        if isinstance(variants, list):
            for v in variants:
                if isinstance(v, dict) and isinstance(v.get("type"), str):
                    types.add(v["type"].lower())
    return ("object" in types), ("array" in types)


def coerce_double_encoded_args(args: dict[str, Any], schema: dict[str, Any] | None) -> dict[str, Any]:
    """Safely unpack JSON-string-encoded dicts/lists from weaker models when schema expects object/array."""
    if not isinstance(args, dict) or not isinstance(schema, dict):
        return args if isinstance(args, dict) else {}
    props = schema.get("properties")
    if not isinstance(props, dict) or not props:
        return args
    out: dict[str, Any] | None = None
    for key, val in args.items():
        if not isinstance(val, str):
            continue
        stripped = val.strip()
        if not stripped or stripped[0] not in "{[":
            continue
        wants_obj, wants_arr = _expects_container_type(props.get(key))
        if not wants_obj and not wants_arr:
            continue
        try:
            decoded = json.loads(stripped)
        except Exception:
            continue
        if (wants_obj and isinstance(decoded, dict)) or (wants_arr and isinstance(decoded, list)):
            if out is None:
                out = dict(args)
            out[key] = decoded
    return out if out is not None else args


@lru_cache(maxsize=512)
def _rust_pattern_validator(pattern: str) -> SchemaValidator | None:
    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern, regex_engine="rust-regex"))
    except Exception:
        return None


def _rust_pattern_check(_validator, pattern, instance, _schema):
    if not isinstance(instance, str) or not isinstance(pattern, str):
        return
    sv = _rust_pattern_validator(pattern)
    if sv is None:
        # Unsupported regex syntax (e.g. backreferences/lookarounds) skipped to avoid Python ReDoS.
        return
    try:
        sv.validate_python(instance)
    except Exception:
        from jsonschema.exceptions import ValidationError
        yield ValidationError(f"{instance!r} does not match pattern {pattern!r}")


_SafeValidator = js_validators.extend(Draft202012Validator, validators={"pattern": _rust_pattern_check})
_EMPTY_REGISTRY = Registry()


def _format_validation_error(err) -> str:
    path = ".".join(str(p) for p in err.absolute_path) or "$"
    validator = str(getattr(err, "validator", "") or "")
    vval = getattr(err, "validator_value", None)
    inst = getattr(err, "instance", None)
    if validator == "maxItems" and isinstance(inst, list):
        return f"- {path}: array has {len(inst)} items, maximum is {vval}"
    if validator == "minItems" and isinstance(inst, list):
        return f"- {path}: array has {len(inst)} items, minimum is {vval}"
    if validator == "maxLength" and isinstance(inst, str):
        return f"- {path}: string length {len(inst)} exceeds maximum {vval}"
    if validator == "minLength" and isinstance(inst, str):
        return f"- {path}: string length {len(inst)} is below minimum {vval}"
    if validator == "enum":
        preview = repr(inst)
        if len(preview) > 60:
            preview = preview[:57] + "..."
        return f"- {path}: {preview} is not one of {vval!r}"
    msg = str(err.message)
    if len(msg) > 220:
        # Preserve both head and tail so jsonschema's trailing reason (e.g. "is too long") is never lost.
        msg = msg[:100] + " ... " + msg[-115:]
    return f"- {path}: {msg}"


def validate_tool_arguments(
    tool_name: str,
    args: dict[str, Any],
    schema: dict[str, Any] | None,
) -> tuple[dict[str, Any], str | None]:
    """Coerce double-encoded JSON args and validate strictly against JSON Schema with Rust regexes."""
    if not isinstance(args, dict):
        return {}, f"Tool {tool_name!r} arguments must be a JSON object, got {type(args).__name__}."
    finite_err = _check_finite_numbers(args)
    if finite_err:
        return args, f"Invalid argument for {tool_name!r}: {finite_err}"
    coerced = coerce_double_encoded_args(args, schema)
    if not isinstance(schema, dict) or not schema:
        return coerced, None
    try:
        validator = _SafeValidator(schema, registry=_EMPTY_REGISTRY)
        raw_errors = list(validator.iter_errors(coerced))
    except Exception:
        # Malformed third-party MCP schema should not block execution; let runtime handle it.
        return coerced, None
    if not raw_errors:
        return coerced, None

    # Prefer best_match on subschema unions and deduplicate repeated root input noise.
    formatted: list[str] = []
    seen: set[str] = set()
    for err in raw_errors:
        target = best_match([err]) or err
        line = _format_validation_error(target)
        if line not in seen:
            seen.add(line)
            formatted.append(line)
        if len(formatted) >= MAX_REPORTED_VALIDATION_ERRORS:
            break
    extra = len(raw_errors) - len(formatted)
    suffix = f"\n... ({extra} more validation error(s))" if extra > 0 else ""
    summary = (
        f"Invalid arguments for tool {tool_name!r} (fix and retry):\n"
        + "\n".join(formatted)
        + suffix
    )
    return coerced, summary


class ToolRetryTracker:
    """Tracks consecutive retryable validation/ModelRetry errors per tool with hard retry cap."""

    def __init__(self, *, max_retries: int = DEFAULT_MAX_TOOL_RETRIES) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self.max_retries = max(1, int(max_retries))

    def record_failure(self, tool_name: str) -> tuple[int, bool]:
        """Increment retry count for tool_name; returns (count, exceeded)."""
        with self._lock:
            count = self._counts.get(tool_name, 0) + 1
            self._counts[tool_name] = count
            return count, count > self.max_retries

    def record_success(self, tool_name: str) -> None:
        with self._lock:
            self._counts.pop(tool_name, None)

    def count_for(self, tool_name: str) -> int:
        with self._lock:
            return self._counts.get(tool_name, 0)


def lookup_tool_parameter_schema(
    tool_declarations: list[dict[str, Any]],
    deferred_declarations: dict[str, dict[str, Any]],
    tool_name: str,
) -> dict[str, Any] | None:
    decl = deferred_declarations.get(tool_name)
    if decl is None:
        for item in tool_declarations or ():
            if not isinstance(item, dict):
                continue
            fn = item.get("function")
            name = fn.get("name") if isinstance(fn, dict) else item.get("name")
            if name == tool_name:
                decl = item
                break
    if not isinstance(decl, dict):
        return None
    fn = decl.get("function")
    params = fn.get("parameters") if isinstance(fn, dict) else decl.get("parameters")
    return params if isinstance(params, dict) else None


def apply_prepare_tool_hooks(
    agent: object,
    declarations: list[dict[str, Any]],
    hooks: list[Any],
) -> list[dict[str, Any]]:
    """Run non-mutating per-turn prepare_tools hooks over a shallow copy of declarations."""
    current = list(declarations or ())
    for hook in hooks:
        if callable(hook):
            updated = hook(agent, list(current))
            if isinstance(updated, list):
                current = updated
    return current


__all__ = [
    "DEFAULT_MAX_TOOL_RETRIES",
    "ToolRetryTracker",
    "ToolRetryableError",
    "apply_prepare_tool_hooks",
    "coerce_double_encoded_args",
    "lookup_tool_parameter_schema",
    "validate_tool_arguments",
]
