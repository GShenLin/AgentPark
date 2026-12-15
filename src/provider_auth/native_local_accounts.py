"""Read-only inspection of host-local CLI native logins (never return secrets or tokens)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import time
import tomllib
from typing_extensions import TypedDict

from src.harness.install_manager import managed_argv
from .ark_cli import read_ark_local_account
from .codex_accounts import CodexOAuthError, _decode_jwt, _validate_auth
from .codex_credential_sync import _local_credential, _read_local_auth
from .codex_quota import CodexQuotaError, read_codex_quota_for_headers
from .credentials import CODEX_ORIGINATOR, CODEX_USER_AGENT
from .doubao_cli_auth import read_doubao_cli_local_account
from .workbuddy_cli_auth import read_workbuddy_cli_local_account
from .dsh_credentials_yaml import (
    DshCredentialsError,
    dsh_credentials_path,
    extract_deepseek_account_grant,
    read_dsh_credentials,
)


class LocalCliAccountDetail(TypedDict):
    label: str
    value: str


class LocalCliAccountStatus(TypedDict):
    id: str
    label: str
    cliInstalled: bool | None
    loggedIn: bool | None
    account: str | None
    plan: str | None
    authMode: str | None
    expiresAt: str | None
    expired: bool
    sourcePath: str | None
    details: list[LocalCliAccountDetail]
    error: str | None
    supportsUsage: bool
    supportsCodexSync: bool
    checkedAt: int


def _iso_from_epoch(value: object) -> tuple[str | None, bool]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None, False
    ts = float(value)
    if ts > 1e12:
        ts /= 1000.0
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return iso, ts <= time.time()


def _cli_installed(harness_id: str, executable: str) -> bool:
    try:
        if managed_argv(harness_id):
            return True
    except (OSError, ValueError, RuntimeError):
        pass
    return shutil.which(executable) is not None


def _read_json_file(path: Path) -> tuple[object | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"无法读取 {path.name}：{exc}"


def _read_codex_local() -> LocalCliAccountStatus:
    checked = int(time.time())
    installed = _cli_installed("codex", "codex") or _cli_installed("codex_acp", "codex-acp")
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
            error=None if missing else str(exc),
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
            error=None,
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
        error="本机 Codex 访问令牌已过期，请先在 Codex 中完成一次正常请求或重新登录。" if expired else None,
        supportsUsage=not expired,
        supportsCodexSync=True,
        checkedAt=checked,
    )


def _read_claude_local() -> LocalCliAccountStatus:
    checked = int(time.time())
    installed = _cli_installed("claude", "claude") or _cli_installed("claude_acp", "claude-agent-acp")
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
    error = profile_error or cred_error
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
    checked = int(time.time())
    installed = _cli_installed("gemini_cli", "gemini")
    gemini_dir = Path.home() / ".gemini"
    accounts_path = gemini_dir / "google_accounts.json"
    settings_path = gemini_dir / "settings.json"

    accounts_data, accounts_error = _read_json_file(accounts_path)
    settings_data, settings_error = _read_json_file(settings_path)

    active_email = None
    details: list[LocalCliAccountDetail] = []
    if isinstance(accounts_data, dict):
        raw_active = accounts_data.get("active")
        if isinstance(raw_active, str) and raw_active.strip():
            active_email = raw_active.strip()
        old = accounts_data.get("old")
        if isinstance(old, list):
            others = [str(item).strip() for item in old if isinstance(item, str) and item.strip()]
            if others:
                details.append({"label": "历史账号", "value": ", ".join(others)})

    auth_mode = None
    if isinstance(settings_data, dict):
        security = settings_data.get("security")
        if isinstance(security, dict) and isinstance(security.get("auth"), dict):
            selected = security["auth"].get("selectedType")
            if isinstance(selected, str) and selected.strip():
                auth_mode = selected.strip()
        if not auth_mode and isinstance(settings_data.get("selectedAuthType"), str):
            auth_mode = settings_data["selectedAuthType"].strip() or None

    return LocalCliAccountStatus(
        id="gemini_cli",
        label="Gemini CLI",
        cliInstalled=installed,
        loggedIn=bool(active_email),
        account=active_email,
        plan=None,
        authMode=auth_mode,
        expiresAt=None,
        expired=False,
        sourcePath=str(accounts_path),
        details=details,
        error=accounts_error or settings_error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


def _read_qwen_local() -> LocalCliAccountStatus:
    checked = int(time.time())
    installed = _cli_installed("qwen_code", "qwen")
    qwen_dir = Path.home() / ".qwen"
    oauth_path = qwen_dir / "oauth_creds.json"
    settings_path = qwen_dir / "settings.json"

    oauth_data, oauth_error = _read_json_file(oauth_path)
    settings_data, settings_error = _read_json_file(settings_path)

    logged_in = False
    account = None
    expires_at = None
    expired = False
    auth_mode = None
    details: list[LocalCliAccountDetail] = []

    if isinstance(oauth_data, dict):
        has_token = any(isinstance(oauth_data.get(k), str) and oauth_data[k].strip() for k in ("access_token", "refresh_token"))
        logged_in = has_token
        if has_token:
            account = str(oauth_data.get("email") or oauth_data.get("resource_url") or "Qwen OAuth 已登录").strip()
            auth_mode = "oauth"
        expires_at, expired = _iso_from_epoch(oauth_data.get("expiry_date") or oauth_data.get("expires_at"))

    if isinstance(settings_data, dict):
        selected = settings_data.get("selectedAuthType")
        if isinstance(selected, str) and selected.strip():
            auth_mode = selected.strip()
        security = settings_data.get("security")
        if not auth_mode and isinstance(security, dict) and isinstance(security.get("auth"), dict):
            selected = security["auth"].get("selectedType")
            if isinstance(selected, str) and selected.strip():
                auth_mode = selected.strip()
        model = settings_data.get("model")
        if isinstance(model, str) and model.strip():
            details.append({"label": "默认模型", "value": model.strip()})

    return LocalCliAccountStatus(
        id="qwen_code",
        label="Qwen Code",
        cliInstalled=installed,
        loggedIn=logged_in,
        account=account,
        plan=None,
        authMode=auth_mode,
        expiresAt=expires_at,
        expired=expired,
        sourcePath=str(oauth_path),
        details=details,
        error=oauth_error or settings_error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


def _read_kimi_local() -> LocalCliAccountStatus:
    checked = int(time.time())
    installed = _cli_installed("kimi_cli", "kimi")
    kimi_dir = Path.home() / ".kimi"
    config_path = kimi_dir / "config.toml"
    cred_dir = kimi_dir / "credentials"

    logged_in = False
    account = None
    auth_mode = None
    expires_at = None
    expired = False
    details: list[LocalCliAccountDetail] = []
    error = None

    if cred_dir.is_dir():
        cred_files = sorted(p for p in cred_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json")
        if cred_files:
            data, read_err = _read_json_file(cred_files[0])
            if read_err:
                error = read_err
            elif isinstance(data, dict):
                has_token = any(isinstance(data.get(k), str) and data[k].strip() for k in ("access_token", "refresh_token"))
                logged_in = has_token
                if has_token:
                    account = str(data.get("email") or data.get("account") or cred_files[0].stem).strip()
                    auth_mode = "oauth"
                expires_at, expired = _iso_from_epoch(data.get("expires_at") or data.get("expiresAt"))

    if config_path.is_file():
        try:
            cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            error = error or f"无法读取 config.toml：{exc}"
        else:
            default_model = cfg.get("default_model")
            if isinstance(default_model, str) and default_model.strip():
                details.append({"label": "默认模型", "value": default_model.strip()})

    return LocalCliAccountStatus(
        id="kimi_cli",
        label="Kimi Code CLI",
        cliInstalled=installed,
        loggedIn=logged_in,
        account=account,
        plan=None,
        authMode=auth_mode,
        expiresAt=expires_at,
        expired=expired,
        sourcePath=str(cred_dir if cred_dir.is_dir() else config_path),
        details=details,
        error=error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


def _read_deepseek_local() -> LocalCliAccountStatus:
    checked = int(time.time())
    installed = _cli_installed("deepseek_harness", "dsh")
    cred_path = dsh_credentials_path()
    logged_in = False
    account = None
    auth_mode = None
    details: list[LocalCliAccountDetail] = []
    error = None

    if cred_path.is_file():
        try:
            doc = read_dsh_credentials(cred_path)
        except DshCredentialsError as exc:
            error = f"无法读取 .credentials.yaml：{exc}"
        else:
            grant = extract_deepseek_account_grant(doc)
            if grant:
                logged_in = True
                auth_mode = "oauth"
                account = "DeepSeek Account（已登录）"
                if grant.get("issuer"):
                    details.append({"label": "授权服务", "value": grant["issuer"]})
            refs = doc.get("refs") if isinstance(doc.get("refs"), dict) else {}
            if isinstance(refs.get("DEEPSEEK_API_KEY"), str) and refs["DEEPSEEK_API_KEY"].strip():
                details.append({"label": "API Key", "value": "已配置（DEEPSEEK_API_KEY）"})
                if not logged_in:
                    logged_in = True
                    auth_mode = "api_key"
                    account = "API Key（.credentials.yaml）"

    return LocalCliAccountStatus(
        id="deepseek_harness",
        label="DeepSeek",
        cliInstalled=installed,
        loggedIn=logged_in,
        account=account,
        plan=None,
        authMode=auth_mode,
        expiresAt=None,
        expired=False,
        sourcePath=str(cred_path),
        details=details,
        error=error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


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
