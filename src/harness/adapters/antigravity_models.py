"""Discover Antigravity CLI native models on demand via `agy models`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from src.harness.antigravity_installation import command as antigravity_command
from src.harness.antigravity_environment import configure_native_environment
from src.harness.install_manager import install_root
from src.harness.process import run_process
from src.workspace_settings import get_workspace_root

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,}$")
_LOCK = threading.Lock()
_CACHE_TTL_CLI_SEC = 300.0
_CACHE_KEY: tuple[str, int] | None = None
_CACHE_EXPIRES_AT = 0.0
_CACHE_VALUE: list[dict[str, str]] | None = None


def clear_antigravity_models_cache() -> None:
    """Reset the cached Antigravity model list."""
    with _LOCK:
        global _CACHE_KEY, _CACHE_EXPIRES_AT, _CACHE_VALUE
        _CACHE_KEY = None
        _CACHE_EXPIRES_AT = 0.0
        _CACHE_VALUE = None


def parse_antigravity_models_output(raw: str) -> list[dict[str, str]]:
    """Parse JSON or plain-text/tabular `agy models` output into `{value, label}` options."""
    cleaned = _ANSI_RE.sub("", str(raw or "")).strip()
    if not cleaned:
        return []
    if cleaned.startswith("[") or cleaned.startswith("{"):
        return _parse_json_models(cleaned)

    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith(("available ", "models", "model ", "id ", "usage:", "run ", "select ", "note:")):
            continue
        if set(line) <= {"-", "=", "_", "|", "+", "─", "│", " "}:
            continue
        line = line.lstrip("*✓>•- ").strip()
        if not line:
            continue
        # Handle pipe-separated or whitespace-separated columns (`slug  Display Name`)
        if "|" in line:
            cells = [cell.strip() for cell in line.split("|") if cell.strip()]
        else:
            cells = re.split(r"\s{2,}|\t+", line, maxsplit=1)
            if len(cells) == 1:
                tokens = line.split(None, 1)
                cells = tokens
        slug = cells[0].strip().rstrip(",:")
        if not _SLUG_RE.match(slug) or slug.lower() in {"model", "id", "name", "models", "default"}:
            continue
        if slug in seen:
            continue
        seen.add(slug)
        detail = cells[1].strip() if len(cells) > 1 else ""
        label = f"{detail} ({slug})" if detail and detail != slug else slug
        options.append({"value": slug, "label": label})
    return options


def _parse_json_models(raw: str) -> list[dict[str, str]]:
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError:
        return []
    items = payload.get("models") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []
    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            slug = item.strip()
            detail = ""
        elif isinstance(item, dict):
            slug = str(item.get("id") or item.get("slug") or item.get("model") or item.get("name") or "").strip()
            detail = str(item.get("display_name") or item.get("displayName") or item.get("label") or "").strip()
        else:
            continue
        if not slug or slug in seen:
            continue
        seen.add(slug)
        label = f"{detail} ({slug})" if detail and detail != slug else slug
        options.append({"value": slug, "label": label})
    return options


def discover_antigravity_models() -> list[dict[str, str]]:
    """Read the native model list; cache only successful CLI responses."""
    global _CACHE_KEY, _CACHE_EXPIRES_AT, _CACHE_VALUE
    argv = antigravity_command(install_root("antigravity"))
    exe_path = Path(argv[0])
    exe_key = (str(exe_path), exe_path.stat().st_mtime_ns)
    with _LOCK:
        if _CACHE_VALUE is None or _CACHE_KEY != exe_key or time.monotonic() >= _CACHE_EXPIRES_AT:
            env = os.environ.copy()
            configure_native_environment(env)
            output = run_process([*argv, "models"], cwd=get_workspace_root(), env=env, timeout=25)
            options = parse_antigravity_models_output(output)
            if not options:
                raise ValueError("agy models 未返回可识别的模型列表。")
            _CACHE_VALUE = options
            _CACHE_KEY = exe_key
            _CACHE_EXPIRES_AT = time.monotonic() + _CACHE_TTL_CLI_SEC
        return [dict(option) for option in _CACHE_VALUE]
