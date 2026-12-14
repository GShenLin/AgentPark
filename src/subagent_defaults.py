"""Machine-local default model and runtime configuration for in-node subagents."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.file_transaction import atomic_write_text
from src.local_model_bindings import model_path
from src.tool.subagent_contract import MAX_BATCH_SIZE, MAX_TIMEOUT_SEC

SUBAGENT_DEFAULTS_FILE = "subagent-defaults.local.json"

ALLOWED_SUBAGENT_DEFAULT_KEYS = frozenset({
    "provider_id",
    "model",
    "thinking",
    "reasoning_effort",
    "reasoning_summary",
    "max_concurrency",
    "timeout_sec",
})

ALLOWED_THINKING = frozenset({"enabled", "disabled"})
ALLOWED_REASONING_EFFORT = frozenset({
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "auto",
})
ALLOWED_REASONING_SUMMARY = frozenset({"auto", "concise", "detailed", "disabled"})


def subagent_defaults_path() -> Path:
    return model_path(SUBAGENT_DEFAULTS_FILE)


def validate_subagent_defaults(raw: object) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("agentNode.subagentDefaults must be an object.")
    unknown = set(raw) - ALLOWED_SUBAGENT_DEFAULT_KEYS
    if unknown:
        raise ValueError(
            f"agentNode.subagentDefaults contains unsupported fields: {sorted(unknown)}"
        )

    cleaned: dict[str, Any] = {}

    for key in ("provider_id", "model", "thinking", "reasoning_effort", "reasoning_summary"):
        if key not in raw or raw[key] is None:
            continue
        value = raw[key]
        if not isinstance(value, str):
            raise ValueError(f"agentNode.subagentDefaults.{key} must be a string.")
        text = value.strip()
        if not text:
            continue
        if key == "thinking" and text not in ALLOWED_THINKING:
            raise ValueError(f"agentNode.subagentDefaults.thinking must be one of {sorted(ALLOWED_THINKING)}.")
        if key == "reasoning_effort" and text not in ALLOWED_REASONING_EFFORT:
            raise ValueError(
                f"agentNode.subagentDefaults.reasoning_effort must be one of {sorted(ALLOWED_REASONING_EFFORT)}."
            )
        if key == "reasoning_summary" and text not in ALLOWED_REASONING_SUMMARY:
            raise ValueError(
                f"agentNode.subagentDefaults.reasoning_summary must be one of {sorted(ALLOWED_REASONING_SUMMARY)}."
            )
        cleaned[key] = text

    if cleaned.get("model") and not cleaned.get("provider_id"):
        raise ValueError("agentNode.subagentDefaults.model requires provider_id.")

    if "max_concurrency" in raw and raw["max_concurrency"] not in (None, ""):
        value = raw["max_concurrency"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_BATCH_SIZE:
            raise ValueError(
                f"agentNode.subagentDefaults.max_concurrency must be an integer between 1 and {MAX_BATCH_SIZE}."
            )
        cleaned["max_concurrency"] = value

    if "timeout_sec" in raw and raw["timeout_sec"] not in (None, ""):
        value = raw["timeout_sec"]
        if isinstance(value, bool) or not isinstance(value, int) or not 5 <= value <= MAX_TIMEOUT_SEC:
            raise ValueError(
                f"agentNode.subagentDefaults.timeout_sec must be an integer between 5 and {MAX_TIMEOUT_SEC}."
            )
        cleaned["timeout_sec"] = value

    return cleaned


def load_subagent_defaults() -> dict[str, Any]:
    path = subagent_defaults_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{path.name}: {exc}") from exc
    return validate_subagent_defaults(raw)


def save_subagent_defaults(data: object) -> dict[str, Any]:
    validated = validate_subagent_defaults(data)
    path = subagent_defaults_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(str(path), json.dumps(validated, ensure_ascii=False, indent=2) + "\n")
    return validated


__all__ = [
    "ALLOWED_REASONING_EFFORT",
    "ALLOWED_REASONING_SUMMARY",
    "ALLOWED_SUBAGENT_DEFAULT_KEYS",
    "ALLOWED_THINKING",
    "SUBAGENT_DEFAULTS_FILE",
    "load_subagent_defaults",
    "save_subagent_defaults",
    "subagent_defaults_path",
    "validate_subagent_defaults",
]
