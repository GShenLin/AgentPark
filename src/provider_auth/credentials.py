from __future__ import annotations

from dataclasses import dataclass

from src.provider_auth_contracts import register_credentials_resolver

from .codex_oauth import RESPONSES_BASE_URL, refresh_authorization as refresh_openai
from .ark_oidc_credentials import resolve_doubao_oauth_api_key
from .deepseek_oauth import read_account_credential as read_deepseek_account
from .google_adc import resolve_vertex_adc_request
from .kimi_oauth import refresh_authorization as refresh_kimi
from .xai_oauth import refresh_authorization as refresh_xai
from .anthropic_oauth import refresh_authorization as refresh_anthropic
from .store import get_account


CODEX_ORIGINATOR = "codex_cli_rs"
CODEX_USER_AGENT = "codex_cli_rs/0.0.0 (Windows; x86_64) AgentPark"


def uses_openai_oauth(config: dict) -> bool:
    mode = str(config.get("authMode") or "").strip().lower()
    provider = config.get("authProvider") or config.get("type") or ("openai" if mode == "codex" else "")
    return mode in {"codex", "oauth"} and str(provider).strip().lower() == "openai"


@dataclass(frozen=True)
class ProviderRequestCredentials:
    base_url: str
    headers: dict[str, str]


def resolve_provider_request_credentials(
    config: dict, *, force_refresh: bool = False, rejected_access_token: str | None = None,
) -> ProviderRequestCredentials:
    auth_mode = str(config.get("authMode") or "api_key").strip().lower()
    provider_id = str(
        config.get("authProvider")
        or config.get("type")
        or ("openai" if auth_mode == "codex" else "")
    ).strip().lower()
    account_id = str(config.get("authAccountId") or "").strip() or None
    if auth_mode == "chatgpt_plan":
        from .chatgpt_plan import RESOURCE, access_token
        if provider_id != "openai" or not account_id:
            raise ValueError("A bound ChatGPT account is required.")
        return ProviderRequestCredentials(RESOURCE, {"Authorization": "Bearer " + access_token(account_id)})
    if auth_mode == "api_key":
        store_provider_id = {"claude": "anthropic", "grok": "xai"}.get(provider_id, provider_id)
        stored = get_account(store_provider_id, account_id) if store_provider_id else None
        api_key = resolve_provider_api_key(config)
        resolved_base_url = str(
            config.get("baseUrl")
            or (stored.base_url if stored and stored.kind == "api_key" else "")
            or ""
        ).rstrip("/")
        if provider_id in {"anthropic", "claude"}:
            return ProviderRequestCredentials(
                base_url=resolved_base_url,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": str(config.get("anthropicVersion") or "2023-06-01"),
                },
            )
        if provider_id == "gemini":
            return ProviderRequestCredentials(
                base_url=resolved_base_url,
                headers={"x-goog-api-key": api_key},
            )
        return ProviderRequestCredentials(
            base_url=resolved_base_url,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    if auth_mode == "vertex_adc" and provider_id in {"gemini", "vertex", "google"}:
        base_url, headers = resolve_vertex_adc_request(config, force_refresh=force_refresh)
        return ProviderRequestCredentials(base_url=base_url, headers=headers)
    if uses_openai_oauth(config):
        if rejected_access_token is None:
            credentials = refresh_openai(force=force_refresh, account_id=account_id)
        else:
            credentials = refresh_openai(account_id=account_id, rejected_access_token=rejected_access_token)
        return ProviderRequestCredentials(
            base_url=RESPONSES_BASE_URL,
            headers={
                "Authorization": f"Bearer {credentials.access_token}",
                "ChatGPT-Account-ID": credentials.account_id,
                "originator": CODEX_ORIGINATOR,
                "User-Agent": CODEX_USER_AGENT,
            },
        )
    if auth_mode == "oauth" and provider_id == "kimi":
        credentials = refresh_kimi(force=force_refresh, account_id=account_id)
        return ProviderRequestCredentials(
            base_url=str(config["baseUrl"]).rstrip("/"),
            headers={"Authorization": f"Bearer {credentials['accessToken']}"},
        )
    if auth_mode == "oauth" and provider_id in {"xai", "grok"}:
        credentials = refresh_xai(force=force_refresh, account_id=account_id)
        return ProviderRequestCredentials(
            base_url=str(config["baseUrl"]).rstrip("/"),
            headers={"Authorization": f"Bearer {credentials['accessToken']}"},
        )
    if auth_mode == "oauth" and provider_id in {"anthropic", "claude"}:
        credentials = refresh_anthropic(force=force_refresh, account_id=account_id)
        return ProviderRequestCredentials(
            base_url=str(config["baseUrl"]).rstrip("/"),
            headers={
                "Authorization": f"Bearer {credentials['accessToken']}",
                "anthropic-version": str(config.get("anthropicVersion") or "2023-06-01"),
            },
        )
    if auth_mode == "oauth" and provider_id == "deepseek":
        credentials = read_deepseek_account(account_id=account_id)
        return ProviderRequestCredentials(
            base_url=str(config["baseUrl"]).rstrip("/"),
            headers={"x-dsh-auth-token": str(credentials["accessToken"])},
        )
    if auth_mode == "oauth" and provider_id in {"doubao", "ark", "volcengine"}:
        api_key = resolve_doubao_oauth_api_key(force=force_refresh, account_id=account_id)
        return ProviderRequestCredentials(
            base_url=str(config["baseUrl"]).rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
        )
    raise ValueError(f"Unsupported provider authMode: {auth_mode}")


def resolve_provider_api_key(config: dict) -> str:
    auth_mode = str(config.get("authMode") or "api_key").strip().lower()
    if auth_mode != "api_key":
        raise ValueError(f"Provider authMode {auth_mode!r} does not use an API key.")
    raw_provider_id = str(config.get("authProvider") or config.get("type") or "").strip().lower()
    provider_id = {"claude": "anthropic", "grok": "xai"}.get(raw_provider_id, raw_provider_id)
    account_id = str(config.get("authAccountId") or "").strip() or None
    stored = get_account(provider_id, account_id) if provider_id else None
    if account_id and (not stored or stored.kind != "api_key"):
        raise ValueError(f"The bound API-key account for {provider_id!r} is unavailable.")
    api_key = str(
        stored.credential.get("apiKey")
        if stored and stored.kind == "api_key"
        else config.get("apiKey") or ""
    )
    if not api_key:
        raise ValueError(f"Provider '{provider_id or 'unknown'}' has no active API-key account.")
    return api_key


__all__ = [
    "ProviderRequestCredentials",
    "resolve_provider_api_key",
    "resolve_provider_request_credentials",
    "uses_openai_oauth",
]


register_credentials_resolver(resolve_provider_request_credentials)
