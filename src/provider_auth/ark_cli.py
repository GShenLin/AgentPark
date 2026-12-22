"""Volcengine Ark (火山方舟) CLI inspection, SSO OAuth login, and local profile sync."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from src.harness.install_manager import managed_argv
from src.harness.node_runtime import NodeRuntime, find_node_runtime
from src.runtime_cancellation import CancellationRequested
from .store import StoredAccount

class ArkOAuthError(RuntimeError):
    """Raised when Volcengine Ark SSO login or local CLI sync fails."""


def arkcli_command_argv(*, runtime: NodeRuntime | None = None) -> list[str] | None:
    managed = managed_argv("ark_cli", runtime=runtime) if runtime is not None else managed_argv("ark_cli")
    if managed is not None:
        return managed
    external = shutil.which("arkcli")
    return [external] if external else None


def arkcli_executable() -> str | None:
    argv = arkcli_command_argv()
    return argv[-1] if argv else None


def arkcli_home_dir() -> Path:
    configured = str(os.environ.get("ARKCLI_HOME") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / ".arkcli").resolve()


def _arkcli_env(*, runtime: NodeRuntime | None = None) -> dict[str, str]:
    env = os.environ.copy()
    active = runtime if runtime is not None else find_node_runtime()
    if active is not None:
        active.configure_env(env)
    env["ARKCLI_NO_UPDATE_NOTIFIER"] = "1"
    env["ARKCLI_CALLER_TYPE"] = "ai_agent"
    env["ARKCLI_CALLER_NAME"] = "agentpark"
    env["ARKCLI_SKILL_NAME"] = "arkcli-auth"
    return env


def _run_arkcli(args: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    try:
        active_rt = find_node_runtime()
        argv = arkcli_command_argv(runtime=active_rt)
        env = _arkcli_env(runtime=active_rt)
    except CancellationRequested:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise ArkOAuthError(str(exc)) from exc
    if not argv:
        raise ArkOAuthError("未检测到本机 arkcli，请先安装 @volcengine/ark-cli。")
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.run([*argv, *args], **kwargs)
    except subprocess.TimeoutExpired:
        raise ArkOAuthError("Ark CLI 执行超时，请重试。") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise ArkOAuthError(f"无法执行 Ark CLI（{type(exc).__name__}）。") from None


def _parse_json_from_output(text: str) -> dict[str, Any] | None:
    stripped = str(text or "").strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def _parse_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                values[key] = val
    except OSError:
        return {}
    return values


def _parse_ark_config_yaml(path: Path) -> dict[str, Any]:
    """Read default_profile and profile blocks from ~/.arkcli/config.yaml without external YAML libs."""
    if not path.is_file():
        return {"default_profile": "", "profiles": {}}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"default_profile": "", "profiles": {}}

    default_profile = ""
    profiles: dict[str, dict[str, str]] = {}
    in_profiles = False
    current_profile: str | None = None
    profile_indent: int | None = None

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_profiles = stripped == "profiles:"
            current_profile = None
            profile_indent = None
            if stripped.startswith("default_profile:"):
                default_profile = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            continue
        if not in_profiles:
            continue
        if ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip().strip('"').strip("'")
        val = val.strip().strip('"').strip("'")
        if profile_indent is None or indent <= profile_indent:
            if not val:
                current_profile = key
                profile_indent = indent
                profiles.setdefault(current_profile, {})
        elif current_profile is not None and val:
            profiles[current_profile][key] = val

    return {"default_profile": default_profile, "profiles": profiles}


def _read_identity_store_metadata(home: Path) -> list[dict[str, Any]]:
    store_dir = home / "identity_store"
    if not store_dir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(store_dir.iterdir()):
        meta_path = child / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            entries.append({"key": child.name, "dir": child, "meta": data})
    return entries


def _resolve_local_ark_api_key(home: Path, active_profile_name: str = "") -> str:
    cfg = _parse_ark_config_yaml(home / "config.yaml")
    profiles = cfg.get("profiles") if isinstance(cfg.get("profiles"), dict) else {}
    target_name = active_profile_name or str(cfg.get("default_profile") or "")
    if target_name and target_name in profiles:
        prof = profiles[target_name]
        for field in ("default_api_key", "api_key", "ark_api_key"):
            val = str(prof.get(field) or "").strip()
            if val:
                return val
    if active_profile_name:
        return ""
    for prof in profiles.values():
        for field in ("default_api_key", "api_key", "ark_api_key"):
            val = str(prof.get(field) or "").strip()
            if val:
                return val
    dotenv = _parse_dotenv(home / ".env")
    return str(dotenv.get("ARK_API_KEY") or "").strip()


def read_ark_local_account() -> dict[str, Any]:
    checked = int(time.time())
    executable: str | None = None
    error: str | None = None
    try:
        executable = arkcli_executable()
    except CancellationRequested:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        error = str(exc)
    installed = executable is not None
    home = arkcli_home_dir()
    details: list[dict[str, str]] = []
    logged_in = False
    account: str | None = None
    plan: str | None = None
    auth_mode: str | None = None
    expired = False

    whoami: dict[str, Any] | None = None
    status_data: dict[str, Any] | None = None

    if installed:
        try:
            proc_status = _run_arkcli(["auth", "status", "--format", "json"], timeout=8.0)
            status_data = _parse_json_from_output(proc_status.stdout)
        except ArkOAuthError as exc:
            error = str(exc)
        try:
            proc_whoami = _run_arkcli(["auth", "whoami", "--format", "json"], timeout=8.0)
            whoami = _parse_json_from_output(proc_whoami.stdout)
        except ArkOAuthError:
            whoami = None

    if isinstance(whoami, dict) or isinstance(status_data, dict):
        w = whoami or {}
        s = status_data or {}
        logged_in = bool(w.get("logged_in") or s.get("logged_in"))
        auth_mode = str(w.get("auth_method") or s.get("auth_method") or "").strip() or None
        expired = bool(w.get("sso_expired"))
        volc_identity = (
            s.get("volc_sso", {}).get("identity")
            if isinstance(s.get("volc_sso"), dict) and isinstance(s["volc_sso"].get("identity"), dict)
            else {}
        )
        name = str(w.get("name") or volc_identity.get("name") or "").strip()
        account_id = str(w.get("account_id") or volc_identity.get("account_id") or "").strip()
        trn = str(w.get("trn") or volc_identity.get("trn") or "").strip()
        account = name or trn or (f"Account {account_id}" if account_id else None)
        active_profile = s.get("active_profile") if isinstance(s.get("active_profile"), dict) else {}
        profile_name = str(active_profile.get("name") or "").strip()
        profile_type = str(active_profile.get("type") or "").strip()
        region = str(w.get("region") or active_profile.get("region") or "").strip()
        project = str(w.get("project_name") or s.get("project_name") or active_profile.get("project") or "").strip()
        if profile_type:
            plan = profile_type
        if account_id:
            details.append({"label": "火山账号 ID", "value": account_id})
        if trn:
            details.append({"label": "IAM TRN", "value": trn})
        if profile_name:
            details.append({"label": "当前 Profile", "value": profile_name})
        if region:
            details.append({"label": "地域", "value": region})
        if project:
            details.append({"label": "项目", "value": project})
        ark_key = s.get("ark_api_key") if isinstance(s.get("ark_api_key"), dict) else {}
        if ark_key.get("status"):
            details.append({"label": "ARK API Key", "value": str(ark_key["status"])})
        if expired and not error:
            error = "本机火山方舟 SSO 令牌已过期，请重新登录。"
    else:
        identities = _read_identity_store_metadata(home)
        cfg = _parse_ark_config_yaml(home / "config.yaml")
        default_profile = str(cfg.get("default_profile") or "").strip()
        if identities:
            meta = identities[0]["meta"]
            logged_in = True
            auth_mode = str(meta.get("source") or "sso").strip()
            name = str(meta.get("name") or meta.get("user_name") or "").strip()
            account_id = str(meta.get("account_id") or "").strip()
            trn = str(meta.get("trn") or "").strip()
            account = name or trn or (f"Account {account_id}" if account_id else identities[0]["key"])
            if account_id:
                details.append({"label": "火山账号 ID", "value": account_id})
            if trn:
                details.append({"label": "IAM TRN", "value": trn})
        if default_profile:
            details.append({"label": "默认 Profile", "value": default_profile})
            prof = (cfg.get("profiles") or {}).get(default_profile)
            if isinstance(prof, dict) and prof.get("type"):
                plan = str(prof["type"])

    return {
        "id": "ark_cli",
        "label": "火山方舟 Ark",
        "cliInstalled": installed,
        "loggedIn": logged_in,
        "account": account,
        "plan": plan,
        "authMode": auth_mode,
        "expiresAt": None,
        "expired": expired,
        "sourcePath": str(home),
        "details": details,
        "error": error,
        "supportsUsage": False,
        "supportsCodexSync": False,
        "checkedAt": checked,
    }


def read_arkcli_json(args: list[str], *, timeout: float) -> dict[str, Any]:
    proc = _run_arkcli([*args, "--format", "json"], timeout=timeout)
    command = " ".join(args[:2])
    if proc.returncode != 0:
        raise ArkOAuthError(f"Ark CLI {command} 执行失败（退出码 {proc.returncode}）。")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise ArkOAuthError(f"Ark CLI {command} 未返回有效 JSON。") from None
    if not isinstance(payload, dict):
        raise ArkOAuthError(f"Ark CLI {command} 未返回 JSON 对象。")
    return payload


def read_ark_profile_identity(profile: str, *, timeout: float) -> dict[str, Any]:
    identity = read_arkcli_json(["auth", "whoami", "--profile", profile], timeout=timeout)
    if identity.get("logged_in") is not True or identity.get("sso_expired") is True:
        raise ArkOAuthError("Ark CLI 的登录已失效或未完成。请在「账号管理 → 火山方舟 Ark」登录原账号后重试。")
    trn = identity.get("trn")
    if not isinstance(trn, str) or not trn.startswith("trn:iam:"):
        raise ArkOAuthError("Ark CLI 未返回可核对的 IAM 身份。请在「账号管理 → 火山方舟 Ark」登录原账号后重试。")
    return identity


def require_bound_ark_profile(account: StoredAccount, *, timeout: float) -> str:
    profile = str(account.credential.get("profile") or "").strip()
    trn = account.credential.get("trn")
    if not profile or not isinstance(trn, str) or not trn.startswith("trn:iam:"):
        raise ArkOAuthError(
            "绑定的 Ark 账号尚未关联 Ark CLI 配置。请在「账号管理 → 火山方舟 Ark」用原账号完成授权，"
            "然后返回刷新模型列表，无需填写 API Key。"
        )
    if read_ark_profile_identity(profile, timeout=timeout)["trn"] != trn:
        raise ArkOAuthError("Ark CLI 的登录身份与绑定账号不一致。请登录原账号，或重新绑定要使用的账号。")
    return profile


def read_ark_local_for_sync() -> tuple[dict[str, Any], str, str, Path]:
    home = arkcli_home_dir()
    status = read_arkcli_json(["auth", "status"], timeout=8.0)
    active = status.get("active_profile")
    profile = active.get("name") if isinstance(active, dict) else None
    if not isinstance(profile, str) or not profile.strip():
        raise ArkOAuthError(
            "Ark CLI 没有可关联的配置。请在「账号管理 → 火山方舟 Ark」完成授权，"
            "或在终端执行 arkcli auth login 完成配置后再同步。"
        )
    profile = profile.strip()
    identity = read_ark_profile_identity(profile, timeout=8.0)
    trn = identity["trn"]
    name = str(identity.get("name") or "").strip()
    credential = {
        "identity": trn,
        "name": name,
        "accountId": str(identity.get("account_id") or "").strip(),
        "trn": trn,
        "profile": profile,
        "region": str(identity.get("region") or "").strip(),
        "project": str(identity.get("project_name") or "").strip(),
        "authMethod": str(identity.get("auth_method") or "").strip(),
    }
    api_key = _resolve_local_ark_api_key(home, profile)
    if api_key:
        credential["apiKey"] = api_key
    return credential, trn, name or profile, home


def apply_ark_local_account(account: StoredAccount) -> Path:
    profile = require_bound_ark_profile(account, timeout=8.0)
    proc = _run_arkcli(["profile", "use", profile], timeout=15.0)
    if proc.returncode != 0:
        raise ArkOAuthError(f"切换 Ark CLI 配置失败（退出码 {proc.returncode}）。")
    return arkcli_home_dir()
