"""Strict fail-closed JSON Schema and request-shape validation for MCP task elicitation."""
from __future__ import annotations

from datetime import date, datetime
import re
from typing import Any

SUPPORTED_ELICITATION_METHOD = "elicitation/create"
_SUPPORTED_ROOT_SCHEMA_KEYS = frozenset({"type", "properties", "required", "additionalProperties", "title", "description", "$schema"})
_SUPPORTED_PROP_SCHEMA_KEYS = frozenset({
    "type", "title", "description", "default", "enum", "enumNames", "const",
    "minLength", "maxLength", "pattern", "format",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "oneOf", "anyOf", "items", "minItems", "maxItems", "uniqueItems",
})
_SUPPORTED_FORMATS = frozenset({"email", "uri", "date", "date-time"})
_SUPPORTED_TYPES = frozenset({"boolean", "integer", "number", "string", "array", "object"})
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://\S+$")


def _exact_json_equal(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def _is_non_neg_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _matches_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "boolean":
        return type(value) is bool
    if expected_type == "integer":
        return type(value) is int
    if expected_type == "number":
        return _is_number(value)
    if expected_type == "string":
        return type(value) is str
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def _matches_format(value: str, fmt: str) -> bool:
    if fmt == "email":
        return bool(_EMAIL_RE.fullmatch(value))
    if fmt == "uri":
        return bool(_URI_RE.fullmatch(value))
    if fmt == "date":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return False
        try:
            date.fromisoformat(value)
            return True
        except ValueError:
            return False
    if fmt == "date-time":
        if "T" not in value and "t" not in value:
            return False
        try:
            normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
            datetime.fromisoformat(normalized)
            return True
        except ValueError:
            return False
    return False


def is_valid_prop_schema(prop_spec: Any) -> bool:
    """Recursively validate property schema keywords and parameter types; fail closed on malformed/unsupported keys."""
    if not isinstance(prop_spec, dict) or not set(prop_spec).issubset(_SUPPORTED_PROP_SCHEMA_KEYS):
        return False
    if "type" in prop_spec and (type(prop_spec["type"]) is not str or prop_spec["type"] not in _SUPPORTED_TYPES):
        return False
    if "enum" in prop_spec and (not isinstance(prop_spec["enum"], list) or not prop_spec["enum"]):
        return False
    for k in ("minLength", "maxLength", "minItems", "maxItems"):
        if k in prop_spec and not _is_non_neg_int(prop_spec[k]):
            return False
    for k in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if k in prop_spec and not _is_number(prop_spec[k]):
            return False
    if "pattern" in prop_spec:
        if type(prop_spec["pattern"]) is not str:
            return False
        try:
            re.compile(prop_spec["pattern"])
        except re.error:
            return False
    if "format" in prop_spec and (type(prop_spec["format"]) is not str or prop_spec["format"] not in _SUPPORTED_FORMATS):
        return False
    if "uniqueItems" in prop_spec and type(prop_spec["uniqueItems"]) is not bool:
        return False
    for branch_key in ("oneOf", "anyOf"):
        if branch_key in prop_spec:
            branches = prop_spec[branch_key]
            if not isinstance(branches, list) or not branches or not all(is_valid_prop_schema(b) for b in branches):
                return False
    if "items" in prop_spec and not is_valid_prop_schema(prop_spec["items"]):
        return False
    return True


def is_valid_requested_schema(schema: Any) -> bool:
    if not isinstance(schema, dict) or not set(schema).issubset(_SUPPORTED_ROOT_SCHEMA_KEYS):
        return False
    if "type" in schema and schema["type"] != "object":
        return False
    if "required" in schema:
        req = schema["required"]
        if not isinstance(req, list) or not all(isinstance(k, str) for k in req):
            return False
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict) or not all(is_valid_prop_schema(v) for v in props.values()):
            return False
    if "additionalProperties" in schema and type(schema["additionalProperties"]) is not bool:
        return False
    return True


def validate_property_value(value: Any, prop_spec: dict[str, Any]) -> bool:
    if not is_valid_prop_schema(prop_spec):
        return False
    if "type" in prop_spec and not _matches_json_type(value, prop_spec["type"]):
        return False
    if "enum" in prop_spec and not any(_exact_json_equal(value, opt) for opt in prop_spec["enum"]):
        return False
    if "const" in prop_spec and not _exact_json_equal(value, prop_spec["const"]):
        return False
    for branch_key in ("oneOf", "anyOf"):
        if branch_key in prop_spec:
            matches = sum(1 for b in prop_spec[branch_key] if validate_property_value(value, b))
            if (branch_key == "oneOf" and matches != 1) or (branch_key == "anyOf" and matches < 1):
                return False
    if isinstance(value, str):
        if "minLength" in prop_spec and len(value) < prop_spec["minLength"]:
            return False
        if "maxLength" in prop_spec and len(value) > prop_spec["maxLength"]:
            return False
        if "pattern" in prop_spec and not re.search(prop_spec["pattern"], value):
            return False
        if "format" in prop_spec and not _matches_format(value, prop_spec["format"]):
            return False
    if _is_number(value):
        if "minimum" in prop_spec and value < prop_spec["minimum"]:
            return False
        if "maximum" in prop_spec and value > prop_spec["maximum"]:
            return False
        if "exclusiveMinimum" in prop_spec and value <= prop_spec["exclusiveMinimum"]:
            return False
        if "exclusiveMaximum" in prop_spec and value >= prop_spec["exclusiveMaximum"]:
            return False
    if isinstance(value, list):
        if "minItems" in prop_spec and len(value) < prop_spec["minItems"]:
            return False
        if "maxItems" in prop_spec and len(value) > prop_spec["maxItems"]:
            return False
        if prop_spec.get("uniqueItems") is True:
            if any(_exact_json_equal(value[i], value[j]) for i in range(len(value)) for j in range(i + 1, len(value))):
                return False
        if "items" in prop_spec and not all(validate_property_value(v, prop_spec["items"]) for v in value):
            return False
    return True


def validate_against_requested_schema(content: dict[str, Any], schema: Any) -> bool:
    """Strictly validate user-supplied content against MCP `requestedSchema` (fail closed on any unsupported/violated constraint)."""
    if schema is None:
        return True
    if not is_valid_requested_schema(schema) or not isinstance(content, dict):
        return False
    for key in schema.get("required") or ():
        if key not in content:
            return False
    properties = schema.get("properties") or {}
    if schema.get("additionalProperties") is False and (set(content) - set(properties)):
        return False
    for prop_name, prop_spec in properties.items():
        if prop_name in content and not validate_property_value(content[prop_name], prop_spec):
            return False
    return True


def parse_mrtr_request_spec(spec: Any) -> tuple[bool, str, dict[str, Any] | None]:
    """Return (supported, message, requested_schema) for one MRTR inputRequest entry; reject empty/malformed shapes."""
    if not isinstance(spec, dict) or not spec:
        return False, "", None
    method = spec.get("method")
    if method is not None:
        if method != SUPPORTED_ELICITATION_METHOD or not isinstance(spec.get("params"), dict):
            return False, "", None
        params = spec["params"]
    elif "params" in spec:
        if not isinstance(spec["params"], dict):
            return False, "", None
        params = spec["params"]
    else:
        params = spec
    if not params:
        return False, "", None
    mode = params.get("mode")
    if mode is not None and (type(mode) is not str or mode.strip().lower() != "form"):
        return False, "", None
    if "requestedSchema" in params:
        if not is_valid_requested_schema(params["requestedSchema"]):
            return False, "", None
        schema: dict[str, Any] | None = params["requestedSchema"]
    else:
        schema = None
    message = str(params.get("message") or params.get("prompt") or "").strip()
    if not message and schema is None and mode is None:
        return False, "", None
    return True, message, schema


__all__ = [
    "SUPPORTED_ELICITATION_METHOD",
    "is_valid_prop_schema",
    "is_valid_requested_schema",
    "parse_mrtr_request_spec",
    "validate_against_requested_schema",
    "validate_property_value",
]
