"""Read-only local account status readers for Gemini CLI, Qwen Code, Kimi CLI, and DeepSeek."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import tomllib
from typing_extensions import TypedDict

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


DetectCliFn = Callable[..., tuple[bool, str | None]]


def iso_from_epoch(value: object) -> tuple[str | None, bool]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None, False
    ts = float(value)
    if ts > 1e12:
        ts /= 1000.0
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return iso, ts <= time.time()


def read_json_file(path: Path) -> tuple[object | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"无法读取 {path.name}：{exc}"


def read_gemini_cli_local(detect_cli: DetectCliFn) -> LocalCliAccountStatus:
    checked = int(time.time())
    installed, cli_error = detect_cli(("gemini_cli", "gemini"))
    gemini_dir = Path.home() / ".gemini"
    accounts_path = gemini_dir / "google_accounts.json"
    settings_path = gemini_dir / "settings.json"

    accounts_data, accounts_error = read_json_file(accounts_path)
    settings_data, settings_error = read_json_file(settings_path)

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
        error=accounts_error or settings_error or cli_error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


def read_qwen_local(detect_cli: DetectCliFn) -> LocalCliAccountStatus:
    checked = int(time.time())
    installed, cli_error = detect_cli(("qwen_code", "qwen"))
    qwen_dir = Path.home() / ".qwen"
    oauth_path = qwen_dir / "oauth_creds.json"
    settings_path = qwen_dir / "settings.json"

    oauth_data, oauth_error = read_json_file(oauth_path)
    settings_data, settings_error = read_json_file(settings_path)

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
        expires_at, expired = iso_from_epoch(oauth_data.get("expiry_date") or oauth_data.get("expires_at"))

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
        error=oauth_error or settings_error or cli_error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


def read_kimi_local(detect_cli: DetectCliFn) -> LocalCliAccountStatus:
    checked = int(time.time())
    installed, cli_error = detect_cli(("kimi_cli", "kimi"))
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
            data, read_err = read_json_file(cred_files[0])
            if read_err:
                error = read_err
            elif isinstance(data, dict):
                has_token = any(isinstance(data.get(k), str) and data[k].strip() for k in ("access_token", "refresh_token"))
                logged_in = has_token
                if has_token:
                    account = str(data.get("email") or data.get("account") or cred_files[0].stem).strip()
                    auth_mode = "oauth"
                expires_at, expired = iso_from_epoch(data.get("expires_at") or data.get("expiresAt"))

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
        error=error or cli_error,
        supportsUsage=False,
        supportsCodexSync=False,
        checkedAt=checked,
    )


def read_deepseek_local(detect_cli: DetectCliFn) -> LocalCliAccountStatus:
    checked = int(time.time())
    installed, cli_error = detect_cli(("deepseek_harness", "dsh"))
    cred_path = dsh_credentials_path()
    logged_in = False
    account = None
    auth_mode = None
    details: list[LocalCliAccountDetail] = []
    error = cli_error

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
