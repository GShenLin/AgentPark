"""Built-in official providers synthesized from AgentPark's .auth account pools."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.provider_auth.store import (
    AuthStoreError,
    get_active_account_id,
    get_model_settings,
    list_accounts,
    list_custom_endpoints,
)
from src.provider_models import account_discovery_binding, provider_model_ids


@dataclass(frozen=True)
class OfficialProviderSpec:
    id: str
    label: str
    store_provider_id: str
    provider_type: str
    oauth_auth_mode: str
    oauth_base_url: str
    official_api_base_url: str
    default_models: tuple[str, ...]
    responses_api: bool = False
    responses_web_socket: bool = False
    responses_replay_reasoning_items: bool | None = None


OFFICIAL_PROVIDER_SPECS: tuple[OfficialProviderSpec, ...] = (
    OfficialProviderSpec(
        id="official:antigravity",
        label="GoogleAntigravity",
        store_provider_id="antigravity",
        provider_type="gemini",
        oauth_auth_mode="",
        oauth_base_url="",
        official_api_base_url="https://generativelanguage.googleapis.com/v1beta",
        default_models=("gemini-2.5-pro", "gemini-2.5-flash"),
    ),
    OfficialProviderSpec(
        id="official:openai",
        label="OpenAI Codex",
        store_provider_id="openai",
        provider_type="openai",
        oauth_auth_mode="codex",
        oauth_base_url="https://chatgpt.com/backend-api/codex",
        official_api_base_url="https://api.openai.com/v1",
        default_models=("gpt-5.4",),
        responses_api=True,
        responses_web_socket=False,
        responses_replay_reasoning_items=False,
    ),
    OfficialProviderSpec(
        id="official:anthropic",
        label="Claude Code",
        store_provider_id="anthropic",
        provider_type="claude",
        oauth_auth_mode="oauth",
        oauth_base_url="https://api.anthropic.com/v1",
        official_api_base_url="https://api.anthropic.com/v1",
        default_models=("claude-sonnet-4-6", "claude-opus-4-6"),
    ),
    OfficialProviderSpec(
        id="official:gemini-cli",
        label="Gemini CLI",
        store_provider_id="gemini-cli",
        provider_type="gemini",
        oauth_auth_mode="",
        oauth_base_url="",
        official_api_base_url="https://generativelanguage.googleapis.com/v1beta",
        default_models=("gemini-2.5-pro", "gemini-2.5-flash"),
    ),
    OfficialProviderSpec(
        id="official:qwen-code",
        label="Qwen Code",
        store_provider_id="qwen-code",
        provider_type="openai",
        oauth_auth_mode="",
        oauth_base_url="",
        official_api_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_models=("qwen3-coder-plus",),
        responses_api=False,
        responses_replay_reasoning_items=False,
    ),
    OfficialProviderSpec(
        id="official:kimi",
        label="Kimi Code CLI",
        store_provider_id="kimi",
        provider_type="kimi",
        oauth_auth_mode="oauth",
        oauth_base_url="https://api.kimi.com/coding/v1",
        official_api_base_url="https://api.moonshot.cn/v1",
        default_models=("kimi-k2.5",),
    ),
    OfficialProviderSpec(
        id="official:deepseek",
        label="DeepSeek",
        store_provider_id="deepseek",
        provider_type="deepseek",
        oauth_auth_mode="oauth",
        oauth_base_url="https://api.deepseek.com",
        official_api_base_url="https://api.deepseek.com",
        default_models=("deepseek-chat", "deepseek-reasoner"),
        responses_api=True,
        responses_web_socket=False,
        responses_replay_reasoning_items=False,
    ),
    OfficialProviderSpec(
        id="official:doubao",
        label="火山方舟 Ark",
        store_provider_id="doubao",
        provider_type="doubao",
        oauth_auth_mode="oauth",
        oauth_base_url="https://ark.cn-beijing.volces.com/api/v3",
        official_api_base_url="https://ark.cn-beijing.volces.com/api/v3",
        default_models=("doubao-seed-1-6-250615",),
        responses_api=True,
        responses_web_socket=False,
    ),
    OfficialProviderSpec(
        id="official:doubao-cli",
        label="豆包 CLI",
        store_provider_id="doubao-cli",
        provider_type="doubao",
        oauth_auth_mode="",
        oauth_base_url="",
        official_api_base_url="https://ark.cn-beijing.volces.com/api/v3",
        default_models=("doubao-seed-1-6-250615",),
        responses_api=True,
        responses_web_socket=False,
    ),
    OfficialProviderSpec(
        id="official:workbuddy-cli",
        label="WorkBuddy Code CLI",
        store_provider_id="workbuddy-cli",
        provider_type="openai",
        oauth_auth_mode="",
        oauth_base_url="",
        official_api_base_url="",
        default_models=(),
        responses_api=False,
        responses_replay_reasoning_items=False,
    ),
)

_SPEC_BY_ID: dict[str, OfficialProviderSpec] = {spec.id: spec for spec in OFFICIAL_PROVIDER_SPECS}
_SPEC_BY_STORE_ID: dict[str, OfficialProviderSpec] = {
    spec.store_provider_id: spec for spec in OFFICIAL_PROVIDER_SPECS
}


def _select_active_account(spec: OfficialProviderSpec) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    try:
        accounts = list_accounts(spec.store_provider_id)
        endpoints = list_custom_endpoints(spec.store_provider_id)
    except AuthStoreError:
        return None, []
    if not accounts:
        return None, endpoints
    active_id = get_active_account_id(spec.store_provider_id) or ""
    active = next((item for item in accounts if item.get("id") == active_id), None)
    if active is None:
        active = accounts[0]
    if active.get("kind") == "oauth" and not spec.oauth_auth_mode:
        # Local-CLI-only OAuth pools (gemini-cli, qwen-code) cannot be used over HTTP;
        # fall back to an API-key account only if one is explicitly configured.
        api_key_account = next((item for item in accounts if item.get("kind") == "api_key"), None)
        return api_key_account, endpoints
    return active, endpoints


def _fallback_models_for_account(
    spec: OfficialProviderSpec,
    *,
    auth_mode: str,
    account_id: str,
    existing_providers: dict[str, Any] | None,
) -> list[str]:
    candidates: list[str] = []
    if isinstance(existing_providers, dict):
        for payload in existing_providers.values():
            if not isinstance(payload, dict):
                continue
            p_type = str(payload.get("type") or "").strip().lower()
            p_mode = str(payload.get("authMode") or "api_key").strip().lower()
            p_account = str(payload.get("authAccountId") or "").strip()
            if p_type == spec.provider_type and p_mode == auth_mode and p_account == account_id:
                for model_id in provider_model_ids(payload):
                    if model_id not in candidates:
                        candidates.append(model_id)
    if candidates:
        return candidates
    return list(spec.default_models)


def _resolve_active_connection(
    spec: OfficialProviderSpec,
    active: dict[str, Any] | None,
) -> tuple[str, str, str]:
    if active is None:
        return "", "", ""
    kind = str(active.get("kind") or "")
    account_id = str(active.get("id") or "")
    if kind == "oauth":
        auth_mode = spec.oauth_auth_mode
        base_url = spec.oauth_base_url
    else:
        auth_mode = "api_key"
        base_url = str(active.get("baseUrl") or "").strip() or spec.official_api_base_url
    return auth_mode, account_id, base_url


def _safe_model_settings(store_provider_id: str) -> dict[str, Any]:
    try:
        return get_model_settings(store_provider_id)
    except AuthStoreError:
        return {"modelsUrlOverride": "", "customModels": []}


def official_provider_model_settings_view(store_provider_id: str) -> dict[str, Any]:
    from src.provider_model_discovery import default_model_list_url

    normalized_store_id = str(store_provider_id or "").strip().lower()
    settings = _safe_model_settings(normalized_store_id)
    spec = _SPEC_BY_STORE_ID.get(normalized_store_id)
    if spec is None:
        return {
            "officialProviderId": "",
            "hasActiveAccount": False,
            "activeAuthMode": "",
            "activeBaseUrl": "",
            "defaultModelsUrl": "",
            "modelsUrlOverride": settings["modelsUrlOverride"],
            "customModels": settings["customModels"],
            "defaultModels": [],
        }

    active, _ = _select_active_account(spec)
    auth_mode, account_id, base_url = _resolve_active_connection(spec, active)
    has_active = active is not None and bool(base_url)
    probe_mode = auth_mode or (spec.oauth_auth_mode if spec.oauth_auth_mode else "api_key")
    probe_base_url = base_url or (
        spec.oauth_base_url if probe_mode in {"codex", "oauth"} and spec.oauth_base_url else spec.official_api_base_url
    )
    default_url = default_model_list_url(
        {
            "type": spec.provider_type,
            "authMode": probe_mode,
            "authProvider": spec.store_provider_id,
            "authAccountId": account_id,
            "baseUrl": probe_base_url,
        }
    )
    return {
        "officialProviderId": spec.id,
        "hasActiveAccount": has_active,
        "activeAuthMode": auth_mode,
        "activeBaseUrl": base_url,
        "defaultModelsUrl": default_url,
        "modelsUrlOverride": settings["modelsUrlOverride"],
        "customModels": settings["customModels"],
        "defaultModels": list(spec.default_models),
    }


def _describe_active(
    active: dict[str, Any],
    endpoints: list[dict[str, Any]],
) -> str:
    account_name = str(active.get("alias") or active.get("identity") or active.get("id") or "").strip()
    kind = str(active.get("kind") or "")
    if kind == "oauth":
        return f"官方 OAuth · {account_name}" if account_name else "官方 OAuth"
    endpoint_id = str(active.get("endpointId") or "").strip()
    if endpoint_id:
        endpoint = next((item for item in endpoints if item.get("id") == endpoint_id), None)
        endpoint_text = str(
            (endpoint.get("label") if endpoint else "")
            or active.get("baseUrl")
            or ""
        ).strip()
        parts = [part for part in (endpoint_text, account_name) if part]
        return "自定义链接 · " + " / ".join(parts) if parts else "自定义链接 API Key"
    return f"官方 API Key · {account_name}" if account_name else "官方 API Key"


def build_official_provider_config(
    spec: OfficialProviderSpec,
    *,
    existing_providers: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    active, endpoints = _select_active_account(spec)
    if active is None:
        return None
    auth_mode, account_id, base_url = _resolve_active_connection(spec, active)
    if not base_url:
        return None

    model_settings = _safe_model_settings(spec.store_provider_id)
    models_url_override = str(model_settings.get("modelsUrlOverride") or "").strip()
    custom_models = list(model_settings.get("customModels") or [])

    binding = account_discovery_binding(
        {
            "type": spec.provider_type,
            "authProvider": spec.store_provider_id,
            "authMode": auth_mode,
            "authAccountId": account_id,
            "baseUrl": base_url,
            **({"modelsUrl": models_url_override} if models_url_override else {}),
        }
    )
    from src.provider_limits.model_snapshot import read_provider_account_models

    discovered = read_provider_account_models(spec.id, binding)
    base_models = (
        discovered
        if discovered
        else _fallback_models_for_account(
            spec,
            auth_mode=auth_mode,
            account_id=account_id,
            existing_providers=existing_providers,
        )
    )
    models = list(dict.fromkeys([*base_models, *custom_models]))

    payload: dict[str, Any] = {
        "type": spec.provider_type,
        "label": spec.label,
        "official": True,
        "description": _describe_active(active, endpoints),
        "model": models if models else "",
        "supportmode": ["chat"],
        "private": False,
        "authMode": auth_mode,
        "authProvider": spec.store_provider_id,
        "authAccountId": account_id,
        "baseUrl": base_url,
    }
    if models_url_override:
        payload["modelsUrl"] = models_url_override
    if spec.responses_api:
        payload["responsesApi"] = True
        payload["responsesWebSocket"] = spec.responses_web_socket
    if spec.responses_replay_reasoning_items is not None:
        payload["responsesReplayReasoningItems"] = spec.responses_replay_reasoning_items
    return payload


def build_official_providers(
    *,
    existing_providers: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    existing = existing_providers if isinstance(existing_providers, dict) else {}
    for spec in OFFICIAL_PROVIDER_SPECS:
        if spec.id in existing:
            continue
        config = build_official_provider_config(spec, existing_providers=existing)
        if config is not None:
            result[spec.id] = config
    return result


def get_official_provider_spec(provider_id: str) -> OfficialProviderSpec | None:
    return _SPEC_BY_ID.get(str(provider_id or "").strip())


__all__ = [
    "OFFICIAL_PROVIDER_SPECS",
    "OfficialProviderSpec",
    "build_official_provider_config",
    "build_official_providers",
    "get_official_provider_spec",
    "official_provider_model_settings_view",
]
