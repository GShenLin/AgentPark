"""Read-only inspection of host-local CLI native logins (never return secrets or tokens)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import time

from src.harness.install_manager import managed_argv
from src.runtime_cancellation import CancellationRequested
from .ark_cli import read_ark_local_account
from .codex_accounts import CodexOAuthError, _decode_jwt, _validate_auth
from .codex_credential_sync import _local_credential, _read_local_auth
from .codex_quota import CodexQuotaError, read_codex_quota_for_headers
from .credentials import CODEX_ORIGINATOR, CODEX_USER_AGENT
from .doubao_cli_auth import read_doubao_cli_local_account
from .native_local_cli_readers import (
    LocalCliAccountDetail,
    LocalCliAccountStatus,
    iso_from_epoch as _iso_from_epoch,
    read_deepseek_local,
    read_gemini_cli_local,
    read_json_file as _read_json_file,
    read_kimi_local,
    read_qwen_local,
)
from .workbuddy_cli_auth import read_workbuddy_cli_local_account


def _cli_installed(harness_id: str, executable: str) -> bool:
    managed = managed_argv(harness_id)
    if managed is not None:
        return True
    return shutil.which(executable) is not None


def _detect_cli_installed(*pairs: tuple[str, str]) -> tuple[bool, str | None]:
    first_error: str | None = None
    for harness_id, executable in pairs:
        try:
            if _cli_installed(harness_id, executable):
                return True, None
        except CancellationRequested:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            if first_error is None:
                first_error = str(exc)
    return False, first_error


def _read_codex_local() -> LocalCliAccountStatus:
    checked = int(time.time())
    installed, cli_error = _detect_cli_installed(("codex", "codex"), ("codex_acp", "codex-acp"))
    configured_home = os.environ.get("CODEX_HOME", "").strip()
    codex_home = (Path(configured_home).expanduser() if configured_home else Path.home() / ".codex").resolve()
    source_path = str(codex_home / "auth.json")
    try:
        payload, source = _read_local_auth()
        source_path = str(source)
    except CodexOAuthError as exc:
        missing = not (codex_home / "auth.json").is_file()
        return LocalCliAccountStatus(
            id="codex",
            label="OpenAI Codex",
            cliInstalled=installed,
            loggedIn=False,
            account=None,
            plan=None,
            authMode=None,
            expiresAt=None,
            expired=False,
            sourcePath=source_path,
            details=[],
            error=(None if missing else str(exc)) or cli_error,
            supportsUsage=False,
            supportsCodexSync=True,
            checkedAt=checked,
        )

    auth_mode = str(payload.get("auth_mode") or "").strip() or None
    details: list[LocalCliAccountDetail] = []
    if auth_mode != "chatgpt":
        has_api_key = isinstance(payload.get("OPENAI_API_KEY"), str) and bool(payload["OPENAI_API_KEY"].strip())
        if has_api_key:
            details.append({"label": "凭据方式", "value": "API Key（auth.json）"})
        return LocalCliAccountStatus(
            id="codex",
            label="OpenAI Codex",
            cliInstalled=installed,
            loggedIn=has_api_key,
            account="API Key" if has_api_key else None,
            plan=None,
            authMode=auth_mode or ("api_key" if has_api_key else None),
            expiresAt=None,
            expired=False,
            sourcePath=source_path,
            details=details,
            error=cli_error,
            supportsUsage=False,
            supportsCodexSync=True,
            checkedAt=checked,
        )

    try:
        tokens, profile = _validate_auth(payload)
        claims = _decode_jwt(tokens["access_token"])
    except CodexOAuthError as exc:
        return LocalCliAccountStatus(
            id="codex",
            label="OpenAI Codex",
            cliInstalled=installed,
            loggedIn=False,
            account=None,
            plan=None,
            authMode=auth_mode,
            expiresAt=None,
            expired=False,
            sourcePath=source_path,
            details=[],
            error=str(exc),
            supportsUsage=False,
            supportsCodexSync=True,
            checkedAt=checked,
        )

    expires_at, expired = _iso_from_epoch(claims.get("exp"))
    account_id = str(tokens.get("account_id") or "")
    if account_id:
        details.append({"label": "Account ID", "value": f"...{account_id[-8:]}"})
    if isinstance(payload.get("last_refresh"), str) and payload["last_refresh"].strip():
        details.append({"label": "上次刷新", "value": payload["last_refresh"].strip()})

    return LocalCliAccountStatus(
        id="codex",
        label="OpenAI Codex",
        cliInstalled=installed,
        loggedIn=True,
        account=profile.get("email") or (f"Account ...{account_id[-8:]}" if account_id else None),
        plan=profile.get("plan_type") or None,
        authMode="chatgpt_oauth",
        expiresAt=expires_at,
        expired=expired,
        sourcePath=source_path,
        details=details,
        error=("本机 Codex 访问令牌已过期，请先在 Codex 中完成一次正常请求或重新登录。" if expired else None) or cli_error,
        supportsUsage=not expired,
        supportsCodexSync=True,
        checkedAt=checked,
    )


def _read_claude_local() -> LocalCliAccountStatus:
    checked = int(time.time())
    installed, cli_error = _detect_cli_installed(("claude", "claude"), ("claude_acp", "claude-agent-acp"))
    home = Path.home()
    claude_json = home / ".claude.json"
    credentials_json = home / ".claude" / ".credentials.json"

    profile_data, profile_error = _read_json_file(claude_json)
    cred_data, cred_error = _read_json_file(credentials_json)

    oauth_account = profile_data.get("oauthAccount") if isinstance(profile_data, dict) else None
    claude_oauth = cred_data.get("claudeAiOauth") if isinstance(cred_data, dict) else None

    email = None
    plan = None
    auth_mode = None
    expires_at = None
    expired = False
    details: list[LocalCliAccountDetail] = []
    sources: list[str] = []

    if isinstance(oauth_account, dict):
        sources.append(str(claude_json))
        email = str(oauth_account.get("emailAddress") or oauth_account.get("displayName") or "").strip() or None
        org = str(oauth_account.get("organizationName") or "").strip()
        role = str(oauth_account.get("organizationRole") or "").strip()
        billing = str(oauth_account.get("billingType") or "").strip()
        if org:
            details.append({"label": "组织", "value": org})
        if role:
            details.append({"label": "角色", "value": role})
        if billing:
            plan = billing
        if isinstance(oauth_account.get("hasExtraUsageEnabled"), bool):
            details.append({"label": "Extra Usage", "value": "已开启" if oauth_account["hasExtraUsageEnabled"] else "未开启"})
        auth_mode = "oauth"

    if isinstance(claude_oauth, dict):
        sources.append(str(credentials_json))
        sub = str(claude_oauth.get("subscriptionType") or "").strip()
        tier = str(claude_oauth.get("rateLimitTier") or "").strip()
        if sub:
            plan = sub
        if tier:
            details.append({"label": "限额档位", "value": tier})
        expires_at, expired = _iso_from_epoch(claude_oauth.get("expiresAt"))
        auth_mode = auth_mode or "oauth"

    logged_in = bool(email or isinstance(claude_oauth, dict))
    error = profile_error or cred_error or cli_error
    if expired and not error:
        error = "本机 Claude Code 访问令牌已过期，请重新登录。"

    return LocalCliAccountStatus(
        id="claude",
        label="Claude Code",
        cliInstalled=installed,
        loggedIn=logged_in,
        account=email,
        plan=plan,
        authMode=auth_mode,
        expiresAt=expires_at,
        expired=expired,
        sourcePath=" / ".join(sources) if sources else str(claude_json),
        details=details,
        error=error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


def _read_gemini_cli_local() -> LocalCliAccountStatus:
    return read_gemini_cli_local(_detect_cli_installed)


def _read_qwen_local() -> LocalCliAccountStatus:
    return read_qwen_local(_detect_cli_installed)


def _read_kimi_local() -> LocalCliAccountStatus:
    return read_kimi_local(_detect_cli_installed)


def _read_deepseek_local() -> LocalCliAccountStatus:
    return read_deepseek_local(_detect_cli_installed)


_LOCAL_READERS = {
    "codex": _read_codex_local,
    "claude": _read_claude_local,
    "gemini_cli": _read_gemini_cli_local,
    "qwen_code": _read_qwen_local,
    "kimi_cli": _read_kimi_local,
    "deepseek_harness": _read_deepseek_local,
    "ark_cli": read_ark_local_account,
    "doubao_cli": read_doubao_cli_local_account,
    "workbuddy_cli": read_workbuddy_cli_local_account,
}


def list_local_accounts() -> list[LocalCliAccountStatus]:
    return [reader() for reader in _LOCAL_READERS.values()]


def read_local_account(target_id: str) -> LocalCliAccountStatus:
    reader = _LOCAL_READERS.get(target_id)
    if reader is None:
        raise KeyError(f"Unknown local native account target: {target_id}")
    return reader()


def read_local_codex_quota() -> dict:
    try:
        credential, _source = _local_credential()
    except CodexOAuthError as exc:
        raise CodexQuotaError(str(exc)) from exc
    tokens = credential["tokens"]
    headers = {
        "Authorization": f"Bearer {tokens['access_token']}",
        "ChatGPT-Account-ID": tokens["account_id"],
        "originator": CODEX_ORIGINATOR,
        "User-Agent": CODEX_USER_AGENT,
    }
    return read_codex_quota_for_headers(headers)


__all__ = [
    "LocalCliAccountDetail",
    "LocalCliAccountStatus",
    "list_local_accounts",
    "read_local_account",
    "read_local_codex_quota",
]
