from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any


INSTRUCTIONS_MODEL_CATALOG_RELATIVE_PATH = os.path.join(
    "instruction",
    "models.json",
)
DEFAULT_AGENT_INSTRUCTION_RELATIVE_PATH = os.path.join(
    "instruction",
    "default_agent_instruction.md",
)
DEFAULT_INSTRUCTIONS_MODEL_SLUG = "gpt-5.5"


def resolve_agent_default_instructions(agent: object) -> str:
    config = getattr(agent, "config", None)
    if not isinstance(config, dict):
        return ""
    if not _default_instructions_enabled(config):
        return ""
    inline = str(config.get("defaultInstructionsText") or "").strip()
    if inline:
        return inline
    return load_default_instructions(
        model=str(config.get("model") or "").strip(),
    )


def load_default_instructions(*, model: str = "") -> str:
    path = _models_catalog_path()
    if os.path.isfile(path):
        models = _load_instruction_models(path)
        if models:
            selected = _select_model(models, model)
            catalog_text = _model_instructions(selected)
            if catalog_text:
                return catalog_text
    default_path = _default_instruction_path()
    if os.path.isfile(default_path):
        return _load_default_instruction_text(default_path)
    return ""


def _default_instructions_enabled(config: dict[str, Any]) -> bool:
    if "defaultInstructions" in config:
        return config.get("defaultInstructions") is not False
    return True


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _models_catalog_path() -> str:
    return os.path.join(_repo_root(), INSTRUCTIONS_MODEL_CATALOG_RELATIVE_PATH)


def _default_instruction_path() -> str:
    return os.path.join(_repo_root(), DEFAULT_AGENT_INSTRUCTION_RELATIVE_PATH)


@lru_cache(maxsize=4)
def _load_default_instruction_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


@lru_cache(maxsize=8)
def _load_instruction_models(path: str) -> tuple[dict[str, Any], ...]:
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return tuple()
    return tuple(model for model in models if isinstance(model, dict))


def _select_model(models: tuple[dict[str, Any], ...], model: str) -> dict[str, Any]:
    wanted = model.strip().lower()
    if wanted:
        for item in models:
            if str(item.get("slug") or "").strip().lower() == wanted:
                return item
    for item in models:
        if str(item.get("slug") or "").strip().lower() == DEFAULT_INSTRUCTIONS_MODEL_SLUG:
            return item
    return models[0] if models else {}


def _model_instructions(model: dict[str, Any]) -> str:
    if not isinstance(model, dict):
        return ""
    return str(model.get("instructions") or "").strip()
