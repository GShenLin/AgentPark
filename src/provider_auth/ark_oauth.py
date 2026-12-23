"""Enroll, validate, and resolve credentials for Volcengine Ark OAuth accounts via arkcli."""
from __future__ import annotations

import threading
import urllib.parse
from typing import Any

from .ark_cli import ArkOAuthError, _resolve_local_ark_api_key, arkcli_home_dir, read_ark_local_for_sync, read_arkcli_json
from .store import StoredAccount, get_account, list_accounts, save_account


def validate_volc_endpoint(raw: object) -> str:
    parsed = urllib.parse.urlparse(str(raw or ""))
    host = str(parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "volcengine.com" or host.endswith(".volcengine.com")):
        raise ArkOAuthError("火山方舟授权服务返回了不受信任的地址。")
    return str(raw)


def _has_linked_ark_profile(credential: dict[str, Any]) -> bool:
    profile = str(credential.get("profile") or "").strip()
    trn = credential.get("trn")
    return bool(profile and isinstance(trn, str) and trn.startswith("trn:iam:"))


def validate_ark_oauth_account(account: StoredAccount | None) -> None:
    if account is None or account.kind != "oauth":
        raise ArkOAuthError("请先在「账号管理 -> 火山方舟 Ark」中登录或导入火山方舟账号。")
    credential = account.credential
    if _has_linked_ark_profile(credential) or str(credential.get("apiKey") or "").strip():
        return
    raise ArkOAuthError(
        "当前火山方舟 OAuth 账号未关联本机 Ark CLI 配置（或旧版浏览器 SSO 凭据已失效）。"
        "请点击「添加 OAuth 账号」重新通过 Ark CLI 登录以更新绑定，或移除旧账号。"
    )


def resolve_doubao_oauth_api_key(*, force: bool = False, account_id: str | None = None) -> str:
    del force
    account = get_account("doubao", account_id)
    validate_ark_oauth_account(account)
    assert account is not None
    credential = account.credential
    api_key = str(credential.get("apiKey") or "").strip()
    if api_key:
        return api_key
    profile_name = str(credential.get("profile") or "").strip()
    if profile_name:
        local_key = _resolve_local_ark_api_key(arkcli_home_dir(), profile_name)
        if local_key:
            return local_key
    raise ArkOAuthError(
        "当前火山方舟 SSO 账号尚未绑定 ARK API Key（火山方舟模型推理数据面需使用 ARK API Key）。"
        "请使用 arkcli 生成/配置 API Key 后点击「同步本机凭据」，或切换为 API Key 认证。"
    )


class ArkLoginManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def start(self) -> dict[str, Any]:
        with self._lock:
            payload = read_arkcli_json(["auth", "login", "volc-sso", "--no-browser"], timeout=25.0)
            if payload.get("stage") != "authorize_pending":
                raise ArkOAuthError("Ark CLI 未返回待授权会话，请重新开始登录。")
            auth_url = validate_volc_endpoint(payload.get("authorize_url"))
            return {
                "started": True,
                "authUrl": auth_url,
                "manualCode": True,
                "manualCodePrompt": "完成火山方舟 SSO 登录后，请粘贴页面显示的授权码。",
            }

    def submit_code(self, code: str) -> dict[str, Any]:
        raw = str(code or "").strip()
        if not raw:
            raise ArkOAuthError("请粘贴火山方舟 SSO 页面显示的授权码。")
        with self._lock:
            payload = read_arkcli_json(
                ["auth", "login", "volc-sso", "--no-browser", "--code", raw], timeout=45.0,
            )
            if payload.get("auth_method") != "sso_no_browser":
                raise ArkOAuthError("Ark CLI 未确认授权成功，请重新完成火山方舟 SSO 登录。")
            credential, identity, alias, _home = read_ark_local_for_sync()
            existing = next((item for item in list_accounts("doubao") if item["identity"] == identity), None)
            save_account("doubao", kind="oauth", credential=credential, identity=identity, alias="" if existing else alias)
        return {"completed": True}


login_manager = ArkLoginManager()
