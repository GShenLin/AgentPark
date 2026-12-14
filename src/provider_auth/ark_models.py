from __future__ import annotations

import time
from typing import Any

from .ark_cli import ArkOAuthError, read_arkcli_json, require_bound_ark_profile
from .store import get_account


def discover_ark_profile_models(provider: dict[str, Any], *, timeout_seconds: float) -> list[str]:
    account_id = str(provider.get("authAccountId") or "").strip()
    account = get_account("doubao", account_id) if account_id else None
    if account is None or account.kind != "oauth":
        raise ArkOAuthError("请先为供应商绑定火山方舟 Ark 登录账号，再刷新模型列表。")
    deadline = time.monotonic() + timeout_seconds
    profile = require_bound_ark_profile(account, timeout=timeout_seconds)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ArkOAuthError("Ark CLI 查询模型列表超时，请重试。")
    payload = read_arkcli_json(["resources", "list", "--profile", profile, "--modality", "text"], timeout=remaining)
    if payload.get("profile") != profile or not isinstance(payload.get("items"), list):
        raise ArkOAuthError("Ark CLI 返回的资源列表无效，或配置与绑定账号不一致。")
    model_ids: dict[str, None] = {}
    for item in payload['items']:
        if not isinstance(item, dict) or not isinstance(item.get('invocable'), bool) or not isinstance(item.get('id'), str) or not item['id'].strip():
            raise ArkOAuthError("Ark CLI 返回了无效的模型资源条目。")
        if item['invocable']:
            model_ids[item['id'].strip()] = None
    return list(model_ids)
