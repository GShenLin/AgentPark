from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlencode

from src.config_loader import ConfigLoader
from src.file_transaction import atomic_write_text
from src.harness.codex_executable import local_client_version
from src.provider_limits.model_snapshot import account_catalog
from src.provider_limits.provider_limit_channel import resolve_provider_test_channel
from src.providers.curl_transport import CurlHttpTransport, CurlTransportError
from src.provider_limits.provider_limit_schema import PROVIDER_LIMIT_SCHEMA_VERSION
from src.provider_limits.provider_limit_schema import provider_limit_path
from src.provider_limits.provider_limit_schema import read_provider_limit_file
from src.provider_auth import resolve_provider_request_credentials
from src.provider_auth.codex_oauth import RESPONSES_BASE_URL
from src.provider_auth.credentials import uses_openai_oauth
from src.provider_models import account_discovery_binding
from src.provider_auth.ark_cli import ArkOAuthError
from src.provider_auth.ark_models import discover_ark_profile_models
from src.provider_model_settings import append_discovered_model_ids


ProgressCallback = Callable[[dict[str, Any]], None]


_CURL = CurlHttpTransport()


def run_provider_model_discovery(
    *,
    timeout_seconds: float = 30.0,
    progress_callback: ProgressCallback | None = None,
    provider_ids: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    loader = ConfigLoader()
    config_path = loader.get_provider_config_path()
    config = loader.get_config()
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    output = _load_existing_provider_limit()
    started = time.monotonic()
    provider_items = [(key, value) for key, value in providers.items() if provider_ids is None or key in provider_ids]
    total = len(provider_items)
    output.update(
        {
            "schema_version": PROVIDER_LIMIT_SCHEMA_VERSION,
            "test_mode": "all_channels",
            "model_refresh_status": "running",
            "model_refresh_started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "model_refresh_completed_providers": 0,
            "model_refresh_total_providers": total,
            "model_refresh_current_provider_id": "",
        }
    )
    path = provider_limit_path()
    _write_snapshot(path, output, started=started)

    for index, (provider_id, provider) in enumerate(provider_items, start=1):
        safe_provider_id = str(provider_id)
        output["model_refresh_current_provider_id"] = safe_provider_id
        _write_snapshot(path, output, started=started)
        _emit_progress(progress_callback, provider_id=safe_provider_id, index=index, total=total, status="running")
        result = discover_provider_models(
            provider if isinstance(provider, dict) else {},
            timeout_seconds=max(1.0, float(timeout_seconds or 30.0)),
        )
        if result["supported"] and not account_discovery_binding(provider):
            append_discovered_model_ids(config_path, safe_provider_id, result["model_ids"])
        _merge_model_result(output, safe_provider_id, provider if isinstance(provider, dict) else {}, result)
        output["model_refresh_completed_providers"] = index
        _write_snapshot(path, output, started=started)
        _emit_progress(progress_callback, provider_id=safe_provider_id, index=index, total=total, status="finished")

    output["model_refresh_status"] = "finished"
    output["model_refresh_finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    output["model_refresh_current_provider_id"] = ""
    _write_snapshot(path, output, started=started)
    return {**output, "path": path}


def default_model_list_url(provider: dict[str, Any]) -> str:
    """Return the default HTTP model-list URL for a provider config, or '' when non-HTTP."""
    provider_type = str(provider.get("type") or "").strip().lower()
    auth_mode = str(provider.get("authMode") or "api_key").strip().lower()
    if provider_type == "openai" and auth_mode == "chatgpt_plan":
        from src.provider_auth import chatgpt_plan
        return chatgpt_plan.RESOURCE + "/models"
    if provider_type in {"doubao", "ark", "volcengine"} and auth_mode == "oauth":
        return ""
    if provider_type not in {"openai", "deepseek", "kimi", "claude", "doubao", "grok", "zhipu", "gemini"}:
        return ""
    if uses_openai_oauth(provider):
        base_url = RESPONSES_BASE_URL
    else:
        base_url = str(provider.get("baseUrl") or "").strip()
    if not base_url:
        return ""
    return base_url.rstrip("/") + "/models"


def discover_provider_models(provider: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
    provider_type = str(provider.get("type") or "").strip()
    tested_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    endpoint = ""
    headers: dict[str, str] = {}
    source = "api"
    client_version = None
    version_source = None
    explicit_models_url = str(provider.get("modelsUrl") or "").strip()
    try:
        if not explicit_models_url and provider_type == "openai" and provider.get("authMode") == "chatgpt_plan":
            from src.provider_auth import chatgpt_plan
            source = "chatgpt_plan"
            endpoint = chatgpt_plan.RESOURCE + "/models"
            credentials = resolve_provider_request_credentials(provider)
            token = credentials.headers["Authorization"].removeprefix("Bearer ")
            model_ids = chatgpt_plan.models(token, timeout=timeout_seconds)
            return _model_result(True, tested_at=tested_at, endpoint=endpoint, model_ids=model_ids,
                                 status_code=200, source=source)
        if not explicit_models_url and provider_type in {"doubao", "ark", "volcengine"} and provider.get("authMode") == "oauth":
            source = "ark_cli"
            model_ids = discover_ark_profile_models(provider, timeout_seconds=timeout_seconds)
            return _model_result(True, tested_at=tested_at, model_ids=model_ids, source=source)
        if not explicit_models_url and provider_type not in {"openai", "deepseek", "kimi", "claude", "doubao", "grok", "zhipu", "gemini"}:
            return _model_result(False, tested_at=tested_at, reason=f"provider type '{provider_type}' has no model discovery endpoint")
        suffix = "/models"
        is_codex_official_endpoint = uses_openai_oauth(provider) and (
            not explicit_models_url
            or explicit_models_url.partition("?")[0].rstrip("/") == RESPONSES_BASE_URL + "/models"
        )
        if is_codex_official_endpoint:
            source = "codex"
            if not explicit_models_url or "client_version=" not in explicit_models_url:
                # Use the installed client's compatibility version. Authentication
                # still comes exclusively from the account bound to this provider.
                version_source = "local_cli"
                client_version = local_client_version(timeout_seconds=timeout_seconds)
                if client_version is None:
                    version_source = "npm"
                    client_version = _latest_codex_client_version(timeout_seconds=timeout_seconds)
                suffix += "?" + urlencode({"client_version": client_version})
        if str(provider.get("authMode") or "api_key").lower() == "api_key" and not provider.get("apiKey") and not provider.get("authAccountId"):
            raise ValueError("provider.apiKey is required")
        credentials = resolve_provider_request_credentials(provider)
        if explicit_models_url:
            endpoint = explicit_models_url
            if is_codex_official_endpoint and client_version and "client_version=" not in endpoint:
                separator = "&" if "?" in endpoint else "?"
                endpoint = f"{endpoint}{separator}{urlencode({'client_version': client_version})}"
        else:
            if not credentials.base_url:
                raise ValueError("provider.baseUrl is required")
            endpoint = credentials.base_url.rstrip("/") + suffix
        headers = dict(credentials.headers)
        response = _CURL._curl_get_text_once_raw(
            url=endpoint,
            headers=headers,
            timeout_sec=timeout_seconds,
            marker="__PROVIDER_MODELS_HTTP_CODE__:",
        )
        if response.status_code < 200 or response.status_code >= 300:
            result = _model_result(
                False,
                tested_at=tested_at,
                endpoint=endpoint,
                reason=_sanitize_error(f"HTTP {response.status_code}: {response.body}", headers),
                status_code=response.status_code,
                source=source,
            )
        else:
            payload = json.loads(response.body)
            model_ids = _extract_model_ids(payload, provider_type, codex=source == "codex")
            result = _model_result(True, tested_at=tested_at, endpoint=endpoint, model_ids=model_ids,
                                   status_code=response.status_code, source=source)
    except ArkOAuthError as exc:
        return _model_result(False, tested_at=tested_at, endpoint=endpoint, reason=str(exc), source=source)
    except CurlTransportError as exc:
        result = _model_result(False, tested_at=tested_at, endpoint=endpoint,
                               reason=_sanitize_error(str(exc), headers), source=source)
    except Exception as exc:
        result = _model_result(False, tested_at=tested_at, endpoint=endpoint,
                               reason=_sanitize_error(f"{type(exc).__name__}: {exc}", headers), source=source)
    if version_source:
        result["client_version_source"] = version_source
    if client_version:
        result["client_version"] = client_version
    return result


def _load_existing_provider_limit() -> dict[str, Any]:
    payload = read_provider_limit_file()
    payload.pop("path", None)
    if not isinstance(payload.get("providers"), dict):
        raise ValueError("ProviderLimit.json field 'providers' must be an object")
    return payload


def _previous_codex_catalog(entry: dict, binding: list[str], result: dict) -> tuple[list[str], str]:
    """A failed refresh may display prior evidence only for this exact Codex account."""
    previous = entry.get("model_discovery")
    if (result["source"] != "codex" or result["supported"] or not binding
            or not isinstance(previous, dict) or previous.get("source") != "codex"
            or previous.get("binding") != binding):
        return [], ""
    url = result.get("endpoint")
    if url and url.partition("?")[0] != RESPONSES_BASE_URL + "/models":
        return [], ""
    return account_catalog(entry, binding)


def _merge_model_result(output: dict[str, Any], provider_id: str, provider: dict[str, Any], result: dict[str, Any]) -> None:
    providers = output.setdefault("providers", {})
    entry = providers.get(provider_id) if isinstance(providers.get(provider_id), dict) else {}
    manual_model_ids = _normalized_model_ids(entry.get("manual_model_ids"))
    binding = account_discovery_binding(provider)
    cached_ids, last_success_at = [], ""
    if uses_openai_oauth(provider) and str(provider.get("authAccountId") or "").strip():
        cached_ids, last_success_at = _previous_codex_catalog(entry, binding, result)
    available = cached_ids if last_success_at else _normalized_model_ids(result["model_ids"])
    if not binding:
        available = _normalized_model_ids([*available, *manual_model_ids])
    entry.update(
        {
            "provider_id": provider_id,
            "type": str(provider.get("type") or entry.get("type") or "").strip(),
            "model": str(provider.get("model") or entry.get("model") or ""),
            "available_model_ids": available,
            "manual_model_ids": manual_model_ids,
            "model_discovery": {
                "supported": result["supported"],
                "tested_at": result["tested_at"],
                "source": result["source"],
                "model_count": len(result["model_ids"]),
                **({"last_success_at": last_success_at, "last_success_count": len(cached_ids)} if last_success_at else {}),
                **{key: result[key] for key in ("client_version_source", "client_version") if key in result},
                **({"binding": binding} if binding else {}),
                **({"endpoint": result["endpoint"]} if result.get("endpoint") else {}),
                **({"reason": result["reason"]} if result.get("reason") else {}),
                **({"status_code": result["status_code"]} if result.get("status_code") else {}),
            },
        }
    )
    entry.setdefault("test_channel", _default_provider_test_channel(provider))
    entry.setdefault("features", {})
    entry.setdefault("unsupported", {})
    providers[provider_id] = entry


def _normalized_model_ids(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for value in values:
        model_id = str(value or "").strip()
        if model_id and model_id not in result:
            result.append(model_id)
    return result


def _default_provider_test_channel(provider: dict[str, Any]) -> str:
    return resolve_provider_test_channel(str(provider.get("type") or ""), provider, "configured")


def _model_result(
    supported: bool,
    *,
    tested_at: str,
    endpoint: str = "",
    model_ids: list[str] | None = None,
    reason: str = "",
    status_code: int = 0,
    source: str = "api",
) -> dict[str, Any]:
    return {
        "supported": bool(supported),
        "source": source,
        "tested_at": tested_at,
        "endpoint": endpoint,
        "model_ids": list(model_ids or []),
        "reason": str(reason or ""),
        "status_code": int(status_code or 0),
    }


def _extract_model_ids(payload: Any, provider_type: str, *, codex: bool = False) -> list[str]:
    if not isinstance(payload, dict):
        raise ValueError("models response must be a JSON object")
    if codex:
        models = payload.get("models")
        if not isinstance(models, list):
            raise ValueError("Codex models response must contain a models list")
        slugs = []
        for item in models:
            slug = item.get("slug") if isinstance(item, dict) else None
            if not isinstance(slug, str) or not slug.strip():
                raise ValueError("Codex model must include a non-empty slug")
            slugs.append(slug.strip())
        return list(dict.fromkeys(slugs))
    items = payload.get("models") if provider_type == "gemini" else payload.get("data")
    if items is None:
        items = payload.get("data") if provider_type == "gemini" else payload.get("models")
    if not isinstance(items, list):
        raise ValueError("models response must contain a list field")
    output: list[str] = []
    seen: set[str] = set()
    for item in items:
        model_id = _model_id_from_item(item, provider_type)
        if model_id and model_id not in seen:
            seen.add(model_id)
            output.append(model_id)
    return output


def _model_id_from_item(item: Any, provider_type: str) -> str:
    if isinstance(item, str):
        value = item
    elif isinstance(item, dict):
        # A voice route is selected in the node's voice catalog. Adding it to
        # the main-model allowlist would send chat requests to a WebRTC route.
        metadata = item.get("metadata")
        if (item.get("owned_by") == "agentpark" and isinstance(metadata, dict)
                and metadata.get("protocols") == ["realtime_calls"]):
            return ""
        value = str(item.get("id") or item.get("slug") or item.get("name") or "").strip()
    else:
        value = ""
    if provider_type == "gemini" and value.startswith("models/"):
        value = value.split("/", 1)[1]
    return value.strip()


def _latest_codex_client_version(*, timeout_seconds: float) -> str:
    """For installations without a Codex CLI, read the published stable package version."""
    endpoint = "https://registry.npmjs.org/@openai/codex/latest"
    try:
        response = _CURL.request(
            url=endpoint,
            headers={"Accept": "application/json", "Cache-Control": "no-cache"},
            timeout_sec=timeout_seconds,
            max_response_bytes=262144,
        )
        if not 200 <= response.status_code < 300:
            raise ValueError(f"HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("name") != "@openai/codex":
            raise ValueError("response must identify package @openai/codex")
        version = payload.get("version")
        if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
            raise ValueError("latest tag must provide a stable Codex version")
        return version
    except (CurlTransportError, ValueError) as exc:
        raise RuntimeError(f"Cannot fetch latest Codex version from {endpoint}: {exc}") from exc


def _write_snapshot(path: str, output: dict[str, Any], *, started: float) -> None:
    output["model_refresh_duration_ms"] = int((time.monotonic() - started) * 1000)
    atomic_write_text(path, json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _emit_progress(callback: ProgressCallback | None, **payload: Any) -> None:
    if callable(callback):
        callback(dict(payload))


def _sanitize_error(text: str, headers: dict[str, str]) -> str:
    output = str(text or "").strip()
    auth = str((headers or {}).get("Authorization") or "")
    if auth.startswith("Bearer "):
        token = auth.removeprefix("Bearer ").strip()
        if token:
            output = output.replace(token, "<redacted>")
    api_key = str((headers or {}).get("x-goog-api-key") or "")
    if api_key:
        output = output.replace(api_key, "<redacted>")
    anthropic_key = str((headers or {}).get("x-api-key") or "")
    if anthropic_key:
        output = output.replace(anthropic_key, "<redacted>")
    return output[:1200]
