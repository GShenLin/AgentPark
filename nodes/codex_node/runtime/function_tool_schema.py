"""Convert typed Python callables into validated Codex dynamic function tools."""
from __future__ import annotations

from collections.abc import Callable, Sequence
import dataclasses
from enum import Enum
import inspect
import json
import logging
import math
import re
import types
from typing import Annotated, Any, Literal, NotRequired, Required, Union, get_args, get_origin, get_type_hints

from .dynamic_tools import CodexDynamicTool, DynamicToolCallContext

logger = logging.getLogger(__name__)

_PARAM_DOC_RE = re.compile(r"^\s*(?:[-*]\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:\([^)]*\))?\s*:\s*(.+?)\s*$")
_SPHINX_PARAM_RE = re.compile(r"^\s*:param\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.+?)\s*$")


def _parse_docstring(doc: str | None) -> tuple[str, dict[str, str]]:
    """Extract summary description and per-parameter descriptions from a docstring."""
    if not doc:
        return "", {}
    cleaned = inspect.cleandoc(doc)
    lines = cleaned.splitlines()
    summary_lines: list[str] = []
    summary_done = False
    param_docs: dict[str, str] = {}
    in_args_section = False
    current_param: str | None = None

    for raw_line in lines:
        stripped = raw_line.strip()
        sphinx_match = _SPHINX_PARAM_RE.match(raw_line)
        if sphinx_match:
            param_docs[sphinx_match.group(1)] = sphinx_match.group(2).strip()
            current_param = sphinx_match.group(1)
            in_args_section = False
            summary_done = True
            continue
        if stripped.lower() in {"args:", "arguments:", "parameters:", "params:"}:
            in_args_section = True
            summary_done = True
            current_param = None
            continue
        if in_args_section:
            if stripped.endswith(":") and not raw_line.startswith((" ", "\t")):
                in_args_section = False
                current_param = None
                continue
            param_match = _PARAM_DOC_RE.match(raw_line)
            if param_match:
                current_param = param_match.group(1)
                param_docs[current_param] = param_match.group(2).strip()
                continue
            if current_param and stripped:
                param_docs[current_param] = f"{param_docs[current_param]} {stripped}".strip()
                continue
            if not stripped:
                current_param = None
                continue
        if not in_args_section and not summary_done and not stripped.startswith(":"):
            if not stripped and summary_lines:
                summary_done = True
                continue
            if stripped:
                summary_lines.append(stripped)
    return " ".join(summary_lines).strip(), param_docs


def _is_typed_dict(tp: Any) -> bool:
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(tp, "__annotations__") and hasattr(tp, "__required_keys__")


def _type_to_json_schema(annotation: Any) -> dict[str, Any]:
    """Derive a strict JSON Schema fragment from a Python type annotation."""
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {}
    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin is Annotated and args:
        base = _type_to_json_schema(args[0])
        for meta in args[1:]:
            if isinstance(meta, str) and meta.strip() and "description" not in base:
                base = {**base, "description": meta.strip()}
        return base

    if annotation is type(None):
        return {"type": "null"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is str:
        return {"type": "string"}
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        values = [member.value for member in annotation]
        schema: dict[str, Any] = {"enum": values}
        if values and all(isinstance(v, str) for v in values):
            schema["type"] = "string"
        elif values and all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            schema["type"] = "integer"
        return schema

    if origin is Literal:
        values = list(args)
        schema = {"enum": values}
        if values and all(isinstance(v, str) for v in values):
            schema["type"] = "string"
        elif values and all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            schema["type"] = "integer"
        elif values and all(isinstance(v, bool) for v in values):
            schema["type"] = "boolean"
        return schema

    if origin in (Union, types.UnionType):
        variants = [_type_to_json_schema(arg) for arg in args]
        return {"anyOf": variants}

    if origin in (Required, NotRequired) and args:
        return _type_to_json_schema(args[0])

    if origin in (list, tuple, set, frozenset, Sequence) or annotation in (list, tuple, set, frozenset, Sequence):
        if origin is tuple and args and not (len(args) == 2 and args[1] is Ellipsis):
            return {
                "type": "array",
                "prefixItems": [_type_to_json_schema(arg) for arg in args],
                "minItems": len(args),
                "maxItems": len(args),
            }
        item_schema = _type_to_json_schema(args[0]) if args and args[0] is not Ellipsis else {}
        return {"type": "array", "items": item_schema}

    if origin is dict or annotation is dict:
        if len(args) == 2:
            if args[0] not in (str, Any):
                raise TypeError(f"Dynamic tool dict keys must be str, got {args[0]!r}")
            return {"type": "object", "additionalProperties": _type_to_json_schema(args[1])}
        return {"type": "object"}

    if _is_typed_dict(annotation):
        hints = get_type_hints(annotation, include_extras=True)
        props = {key: _type_to_json_schema(val) for key, val in hints.items()}
        req = sorted(str(k) for k in getattr(annotation, "__required_keys__", ()))
        return {
            "type": "object",
            "properties": props,
            "required": req,
            "additionalProperties": False,
        }

    if dataclasses.is_dataclass(annotation) and isinstance(annotation, type):
        hints = get_type_hints(annotation, include_extras=True)
        props: dict[str, Any] = {}
        req: list[str] = []
        for fld in dataclasses.fields(annotation):
            props[fld.name] = _type_to_json_schema(hints.get(fld.name, Any))
            if fld.default is dataclasses.MISSING and fld.default_factory is dataclasses.MISSING:
                req.append(fld.name)
        return {
            "type": "object",
            "properties": props,
            "required": req,
            "additionalProperties": False,
        }

    raise TypeError(f"Unsupported dynamic tool parameter annotation: {annotation!r}")


def _validate_value_against_schema(value: Any, schema: dict[str, Any], path: str) -> None:
    """Validate a JSON-decoded argument value against our derived JSON Schema."""
    if not schema:
        return
    if "anyOf" in schema:
        errors: list[str] = []
        for variant in schema["anyOf"]:
            try:
                _validate_value_against_schema(value, variant, path)
                return
            except ValueError as exc:
                errors.append(str(exc))
        raise ValueError(f"{path} did not match any allowed type ({'; '.join(errors)})")
    if "enum" in schema:
        allowed = schema["enum"]
        if not any(value == item and type(value) is type(item) for item in allowed):
            raise ValueError(f"{path} must be one of {allowed!r}")
        return
    expected = schema.get("type")
    if expected == "null":
        if value is not None:
            raise ValueError(f"{path} must be null")
    elif expected == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{path} must be a boolean")
    elif expected == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{path} must be an integer")
    elif expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{path} must be a finite number")
    elif expected == "string":
        if not isinstance(value, str):
            raise ValueError(f"{path} must be a string")
    elif expected == "array":
        if not isinstance(value, list):
            raise ValueError(f"{path} must be an array")
        prefix_items = schema.get("prefixItems")
        if isinstance(prefix_items, list):
            if len(value) != len(prefix_items):
                raise ValueError(f"{path} must have exactly {len(prefix_items)} items")
            for idx, (elem, sub_schema) in enumerate(zip(value, prefix_items)):
                _validate_value_against_schema(elem, sub_schema, f"{path}[{idx}]")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, elem in enumerate(value):
                _validate_value_against_schema(elem, item_schema, f"{path}[{idx}]")
    elif expected == "object":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object")
        props = schema.get("properties")
        required = schema.get("required") or []
        for req_key in required:
            if req_key not in value:
                raise ValueError(f"{path}.{req_key} is required")
        if isinstance(props, dict):
            for key, item_val in value.items():
                if key in props:
                    _validate_value_against_schema(item_val, props[key], f"{path}.{key}")
                elif schema.get("additionalProperties") is False:
                    raise ValueError(f"{path}.{key} is not an allowed property")
        extra_schema = schema.get("additionalProperties")
        if isinstance(extra_schema, dict):
            for key, item_val in value.items():
                if not isinstance(props, dict) or key not in props:
                    _validate_value_against_schema(item_val, extra_schema, f"{path}.{key}")


def _hydrate_value(value: Any, annotation: Any) -> Any:
    """Coerce validated JSON primitives into typed Python values (Enum, dataclass, tuple, set)."""
    if value is None or annotation is inspect.Parameter.empty or annotation is Any:
        return value
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (Annotated, Required, NotRequired) and args:
        return _hydrate_value(value, args[0])
    if origin in (Union, types.UnionType):
        for candidate in args:
            if candidate is type(None):
                continue
            try:
                return _hydrate_value(value, candidate)
            except (TypeError, ValueError):
                continue
        return value
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return annotation(value)
    if dataclasses.is_dataclass(annotation) and isinstance(annotation, type) and isinstance(value, dict):
        dc_hints = get_type_hints(annotation, include_extras=True)
        return annotation(**{k: _hydrate_value(v, dc_hints.get(k, Any)) for k, v in value.items()})
    if isinstance(value, list):
        if origin is tuple or annotation is tuple:
            if args and not (len(args) == 2 and args[1] is Ellipsis):
                return tuple(_hydrate_value(v, a) for v, a in zip(value, args))
            elem_tp = args[0] if args else Any
            return tuple(_hydrate_value(v, elem_tp) for v in value)
        if origin is set or annotation is set:
            elem_tp = args[0] if args else Any
            return {_hydrate_value(v, elem_tp) for v in value}
        if origin is frozenset or annotation is frozenset:
            elem_tp = args[0] if args else Any
            return frozenset(_hydrate_value(v, elem_tp) for v in value)
        if origin in (list, Sequence) and args:
            return [_hydrate_value(v, args[0]) for v in value]
    return value


def function_to_dynamic_tool(
    fn: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
) -> CodexDynamicTool:
    """Wrap a typed Python function as a CodexDynamicTool with schema derivation and validation."""
    if not callable(fn):
        raise TypeError("function_to_dynamic_tool expects a callable.")
    tool_name = str(name or getattr(fn, "__name__", "")).strip()
    if not tool_name or tool_name == "<lambda>":
        raise ValueError("Dynamic tool requires a non-empty name (pass name= explicitly for lambdas).")

    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn, include_extras=True)
    except Exception:
        hints = {}
    doc_summary, param_docs = _parse_docstring(inspect.getdoc(fn))
    tool_description = str(description if description is not None else (doc_summary or f"Invoke {tool_name}.")).strip()

    properties: dict[str, dict[str, Any]] = {}
    param_annotations: dict[str, Any] = {}
    required: list[str] = []
    context_param_name: str | None = None

    for param_name, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise TypeError(f"Dynamic tool {tool_name!r} cannot use *args or **kwargs ({param_name}).")
        if param.kind == inspect.Parameter.POSITIONAL_ONLY:
            raise TypeError(f"Dynamic tool {tool_name!r} cannot use positional-only parameter {param_name!r}.")
        annotation = hints.get(param_name, param.annotation)
        if annotation is DynamicToolCallContext:
            if context_param_name is not None:
                raise TypeError(f"Dynamic tool {tool_name!r} declares multiple DynamicToolCallContext parameters.")
            context_param_name = param_name
            continue
        param_annotations[param_name] = annotation
        prop_schema = _type_to_json_schema(annotation)
        if param_name in param_docs and "description" not in prop_schema:
            prop_schema = {**prop_schema, "description": param_docs[param_name]}
        properties[param_name] = prop_schema
        if param.default is inspect.Parameter.empty:
            required.append(param_name)

    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }

    def _execute(arguments: Any, ctx: DynamicToolCallContext) -> str:
        raw_args: Any = {} if arguments is None else arguments
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                logger.warning("Dynamic tool %r received invalid JSON arguments: %s", tool_name, exc)
                raise ValueError("Invalid dynamic tool arguments") from None
        try:
            _validate_value_against_schema(raw_args, input_schema, "arguments")
        except ValueError as exc:
            logger.warning("Dynamic tool %r argument validation failed: %s", tool_name, exc)
            raise ValueError("Dynamic tool argument validation failed") from None

        call_kwargs = {
            k: _hydrate_value(v, param_annotations.get(k, Any))
            for k, v in dict(raw_args).items()
        }
        if context_param_name is not None:
            call_kwargs[context_param_name] = ctx
        try:
            result = fn(**call_kwargs)
        except Exception:
            logger.exception("Dynamic function tool %r raised an internal error", tool_name)
            # Mask internal exception details so host secrets/stack traces never reach Codex.
            raise RuntimeError("Dynamic tool execution failed") from None

        if isinstance(result, str):
            return result
        if result is None:
            return ""
        try:
            return json.dumps(result, ensure_ascii=False)
        except TypeError:
            logger.exception("Dynamic function tool %r returned non-JSON-serializable result", tool_name)
            raise RuntimeError("Dynamic tool execution failed") from None

    return CodexDynamicTool(
        name=tool_name,
        description=tool_description,
        input_schema=input_schema,
        execute=_execute,
    )


__all__ = ["function_to_dynamic_tool"]
