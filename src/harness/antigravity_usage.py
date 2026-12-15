"""On-demand quota/usage inspection via the local Antigravity CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
from typing_extensions import TypedDict

from .antigravity_environment import configure_native_environment
from .install_manager import command_argv, runtime_lease

_STRIPPED_ENV_KEYS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_GENAI_USE_VERTEXAI",
)
_SECRET_KEY_FRAGMENTS = ("token", "secret", "password", "cookie", "apikey", "api_key", "authorization")


class AntigravityUsageError(RuntimeError):
    pass


class AntigravityQuotaItem(TypedDict):
    label: str
    remainingPercent: float | None
    usedPercent: float | None
    resetAt: str | None
    detail: str | None


class AntigravityUsageResult(TypedDict):
    checkedAt: int
    tier: str | None
    email: str | None
    items: list[AntigravityQuotaItem]
    raw: dict | list


def _sanitize_raw(value: object) -> object:
    if isinstance(value, dict):
        cleaned: dict[str, object] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(fragment in lowered for fragment in _SECRET_KEY_FRAGMENTS):
                continue
            cleaned[str(key)] = _sanitize_raw(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_raw(item) for item in value]
    return value


def _to_percent(value: object, *, is_fraction: bool = False) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if is_fraction or (0.0 <= numeric <= 1.0 and numeric not in (0.0, 1.0)):
        numeric *= 100.0
    if not 0.0 <= numeric <= 100.0:
        return None
    return round(numeric, 2)


def _first_string(obj: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            nested = _first_string(value, ("name", "displayName", "label", "title", "id"))
            if nested:
                return nested
    return None


def _parse_quota_item(entry: dict, fallback_label: str = "") -> AntigravityQuotaItem | None:
    label = _first_string(entry, ("label", "name", "displayName", "model", "modelId", "pool", "bucket", "category", "id")) or fallback_label
    if not label:
        return None

    remaining: float | None = None
    used: float | None = None
    for key, fraction in (
        ("remainingPercent", False),
        ("remaining_percent", False),
        ("remainingFraction", True),
        ("remaining_fraction", True),
        ("remaining", False),
    ):
        if key in entry:
            remaining = _to_percent(entry.get(key), is_fraction=fraction)
            if remaining is not None:
                break
    for key, fraction in (
        ("usedPercent", False),
        ("used_percent", False),
        ("usedFraction", True),
        ("used_fraction", True),
    ):
        if key in entry:
            used = _to_percent(entry.get(key), is_fraction=fraction)
            if used is not None:
                break
    if remaining is None and used is not None:
        remaining = round(100.0 - used, 2)
    elif used is None and remaining is not None:
        used = round(100.0 - remaining, 2)

    reset_val = None
    for key in ("resetAt", "reset_at", "resetsAt", "resets_at", "resetTime", "reset_time", "nextReset"):
        raw_reset = entry.get(key)
        if isinstance(raw_reset, str) and raw_reset.strip():
            reset_val = raw_reset.strip()
            break
        if isinstance(raw_reset, (int, float)) and not isinstance(raw_reset, bool) and raw_reset > 0:
            reset_val = str(int(raw_reset))
            break

    detail = _first_string(entry, ("status", "window", "period", "description", "note"))
    if remaining is None and used is None and reset_val is None and detail is None:
        return None
    return AntigravityQuotaItem(
        label=label,
        remainingPercent=remaining,
        usedPercent=used,
        resetAt=reset_val,
        detail=detail,
    )


def parse_antigravity_usage_payload(payload: object, *, checked_at: int | None = None) -> AntigravityUsageResult:
    if not isinstance(payload, (dict, list)):
        raise AntigravityUsageError("Antigravity CLI returned an unrecognized usage payload.")
    sanitized = _sanitize_raw(payload)
    tier: str | None = None
    email: str | None = None
    items: list[AntigravityQuotaItem] = []

    if isinstance(payload, dict):
        tier = _first_string(payload, ("tier", "plan", "planName", "subscriptionTier", "userTier"))
        email = _first_string(payload, ("email", "accountEmail", "account"))
        for container_key in ("quotas", "pools", "buckets", "models", "windows", "items", "limits", "usage"):
            container = payload.get(container_key)
            if isinstance(container, list):
                for entry in container:
                    if isinstance(entry, dict):
                        parsed = _parse_quota_item(entry)
                        if parsed is not None:
                            items.append(parsed)
            elif isinstance(container, dict):
                for sub_key, sub_val in container.items():
                    if isinstance(sub_val, dict):
                        parsed = _parse_quota_item(sub_val, fallback_label=str(sub_key))
                        if parsed is not None:
                            items.append(parsed)
        if not items:
            direct = _parse_quota_item(payload, fallback_label=tier or "Quota")
            if direct is not None:
                items.append(direct)
    else:
        for entry in payload:
            if isinstance(entry, dict):
                parsed = _parse_quota_item(entry)
                if parsed is not None:
                    items.append(parsed)

    return AntigravityUsageResult(
        checkedAt=checked_at if checked_at is not None else int(time.time()),
        tier=tier,
        email=email,
        items=items,
        raw=sanitized if isinstance(sanitized, (dict, list)) else {},
    )


def read_antigravity_usage(*, timeout_sec: float = 25.0) -> AntigravityUsageResult:
    with runtime_lease("antigravity"):
        try:
            argv = [*command_argv("antigravity"), "usage", "--json"]
        except RuntimeError as exc:
            raise AntigravityUsageError(str(exc)) from exc
        env = os.environ.copy()
        configure_native_environment(env)
        for key in _STRIPPED_ENV_KEYS:
            env.pop(key, None)
        try:
            completed = subprocess.run(
                argv,
                cwd=str(Path.home()),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except subprocess.TimeoutExpired as exc:
            raise AntigravityUsageError("Antigravity CLI 用量查询超时，请检查本机网络或代理设置后重试。") from exc
        except OSError as exc:
            raise AntigravityUsageError(f"无法启动 Antigravity CLI 查询用量：{exc}") from exc

    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if completed.returncode != 0:
        detail = stderr or stdout or f"退出码 {completed.returncode}"
        raise AntigravityUsageError(detail)
    if not stdout:
        raise AntigravityUsageError("Antigravity CLI 未返回用量数据。")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AntigravityUsageError(f"Antigravity CLI 返回的 JSON 无法解析：{stdout[:300]}") from exc
    return parse_antigravity_usage_payload(payload)
