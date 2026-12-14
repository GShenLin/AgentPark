"""Refresh previously stored Volcengine OIDC credentials without enrolling new accounts."""
from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.parse
from typing import Any

from src.providers.curl_transport import CurlHttpError, CurlHttpTransport, CurlTransportError

from .ark_cli import ArkOAuthError, _resolve_local_ark_api_key, arkcli_home_dir
from .store import get_account, update_account_credential


VOLC_ISSUER = "https://signin.volcengine.com"
VOLC_DISCOVERY_URL = f"{VOLC_ISSUER}/authorize/oauth/.well-known/openid-configuration"
VOLC_SAME_DEVICE_CLIENT_ID = "trn:signin:::devtools/same-device"
REFRESH_MARGIN_SECONDS = 300


def _request_oidc_json(url: str, *, data: dict[str, str] | None = None) -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": "AgentPark/1.0"}
    body: bytes | None = None
    method = "GET"
    if data is not None:
        method = "POST"
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode(data).encode("utf-8")
    try:
        response = CurlHttpTransport().request(url=url, method=method, headers=headers, body=body, timeout_sec=30)
        response.raise_for_status()
        payload = json.loads(response.content.decode("utf-8"))
    except CurlHttpError as exc:
        detail = exc.content.decode("utf-8", errors="replace")[:500]
        raise ArkOAuthError(f"火山引擎 SSO 返回 HTTP {exc.status_code}: {detail}") from exc
    except (CurlTransportError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise ArkOAuthError(f"火山引擎 SSO 请求失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise ArkOAuthError("火山引擎 SSO 返回了无效响应。")
    return payload


def validate_volc_endpoint(raw: object) -> str:
    parsed = urllib.parse.urlparse(str(raw or ""))
    host = str(parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "volcengine.com" or host.endswith(".volcengine.com")):
        raise ArkOAuthError("火山方舟授权服务返回了不受信任的地址。")
    return str(raw)


def _discover_volc_oidc() -> tuple[str, str]:
    payload = _request_oidc_json(VOLC_DISCOVERY_URL)
    return (
        validate_volc_endpoint(payload.get("authorization_endpoint")),
        validate_volc_endpoint(payload.get("token_endpoint")),
    )


def _decode_jwt_claims(token: str) -> dict[str, Any]:
    parts = str(token or "").split(".")
    if len(parts) != 3 or not parts[1]:
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        parsed = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return {}


def _normalize_oidc_tokens(payload: dict[str, Any], *, refresh_fallback: str = "") -> tuple[dict[str, Any], str, str]:
    access = str(payload.get("access_token") or "").strip()
    id_token = str(payload.get("id_token") or "").strip()
    refresh = str(payload.get("refresh_token") or refresh_fallback).strip()
    if not access and not id_token:
        raise ArkOAuthError("火山引擎 SSO 未返回有效令牌。")
    claims = _decode_jwt_claims(id_token) or _decode_jwt_claims(access)
    sub = str(claims.get("sub") or claims.get("account_id") or "").strip()
    trn = str(claims.get("trn") or "").strip()
    name = str(claims.get("name") or claims.get("preferred_username") or claims.get("email") or "").strip()
    identity = trn or (f"volc-{sub}" if sub else "") or name
    if not identity:
        identity = f"volc-{hashlib.sha256((id_token or access).encode('utf-8')).hexdigest()[:8]}"
    alias = name or trn or identity
    credential: dict[str, Any] = {
        "accessToken": access or id_token,
        "idToken": id_token,
        "refreshToken": refresh,
        "clientId": VOLC_SAME_DEVICE_CLIENT_ID,
        "expiresAt": int(time.time()) + max(60, int(payload.get("expires_in") or 3600)),
        "identity": identity,
        "name": name,
        "accountId": sub,
        "trn": trn,
        "authMethod": "sso",
    }
    return credential, identity, alias


def refresh_authorization(*, force: bool = False, account_id: str | None = None) -> dict[str, Any]:
    account = get_account("doubao", account_id)
    if account is None or account.kind != "oauth":
        raise ArkOAuthError("请先在「账号管理 -> 火山方舟 Ark」中登录或导入火山方舟账号。")
    credential = dict(account.credential)
    refresh_token = str(credential.get("refreshToken") or "").strip()
    expires_at = int(credential.get("expiresAt") or 0)
    if refresh_token and (force or (expires_at and expires_at <= int(time.time()) + REFRESH_MARGIN_SECONDS)):
        _auth_url, token_url = _discover_volc_oidc()
        refreshed, _identity, _alias = _normalize_oidc_tokens(
            _request_oidc_json(
                token_url,
                data={
                    "grant_type": "refresh_token",
                    "client_id": str(credential.get("clientId") or VOLC_SAME_DEVICE_CLIENT_ID),
                    "refresh_token": refresh_token,
                },
            ),
            refresh_fallback=refresh_token,
        )
        # Preserve linked profile and ARK API key across OIDC refresh.
        for key in ("apiKey", "profile", "region", "project"):
            if credential.get(key) and not refreshed.get(key):
                refreshed[key] = credential[key]
        update_account_credential("doubao", account.id, refreshed)
        return refreshed
    return credential


def resolve_doubao_oauth_api_key(*, force: bool = False, account_id: str | None = None) -> str:
    credential = refresh_authorization(force=force, account_id=account_id)
    api_key = str(credential.get("apiKey") or "").strip()
    if api_key:
        return api_key
    # Attempt to resolve from matching local ~/.arkcli profile if available.
    profile_name = str(credential.get("profile") or "").strip()
    if profile_name:
        local_key = _resolve_local_ark_api_key(arkcli_home_dir(), profile_name)
        if local_key:
            return local_key
    raise ArkOAuthError(
        "当前火山方舟 SSO 账号尚未绑定 ARK API Key（火山方舟模型推理数据面需使用 ARK API Key）。"
        "请安装并使用 arkcli 完成登录/生成 Key 后点击「同步本机凭据」，或切换为 API Key 认证。"
    )
