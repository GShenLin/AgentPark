"""Enroll Ark accounts using the official CLI's two-step native SSO flow."""
from __future__ import annotations

import threading
from typing import Any

from .ark_cli import ArkOAuthError, read_ark_local_for_sync, read_arkcli_json
from .ark_oidc_credentials import validate_volc_endpoint
from .store import list_accounts, save_account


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
