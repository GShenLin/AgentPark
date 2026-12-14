"""Read the backend user's Codex credentials for import, sync, or automatic recovery."""

from __future__ import annotations

import json
import os
import time
import tomllib
from pathlib import Path

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from .codex_accounts import CodexOAuthError, _decode_jwt, _validate_auth, _write_auth, same_codex_account, save_codex_login
from .store import get_account, list_accounts, provider_auth_dir, set_active_account


def _codex_home_for_file_store() -> Path:
    configured_home = os.environ.get("CODEX_HOME", "").strip()
    codex_home = Path(configured_home).expanduser() if configured_home else Path.home() / ".codex"
    codex_home = codex_home.resolve()
    config_path = codex_home / "config.toml"
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise CodexOAuthError("无法读取本机 Codex 配置，请检查 config.toml。") from exc
    if config.get("cli_auth_credentials_store", "file") != "file":
        raise CodexOAuthError(
            "此入口仅支持 Codex 的 file 凭据存储；当前配置使用其他存储方式。"
            "请使用添加 OAuth 账号独立登录，避免读取或写入可能冲突的 auth.json 副本。"
        )
    return codex_home


def _read_local_auth() -> tuple[dict, Path]:
    codex_home = _codex_home_for_file_store()
    source = codex_home / "auth.json"
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CodexOAuthError(
            f"未找到 {source}。读取位置是运行 AgentPark 服务的设备和系统用户，"
            "请确认该用户的 Codex 已登录并使用文件存储。"
        ) from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CodexOAuthError("无法读取本机 Codex auth.json，请检查文件权限和 JSON 格式。") from exc
    if not isinstance(payload, dict):
        raise CodexOAuthError("本机 Codex auth.json 必须是 JSON 对象。")
    return payload, source


def _validate_source(payload: dict) -> tuple[dict, dict]:
    # Reject malformed fields before the existing OAuth validator's coercions.
    tokens = payload.get("tokens")
    if payload.get("auth_mode") != "chatgpt" or not isinstance(tokens, dict):
        raise CodexOAuthError("本机 Codex 未使用 ChatGPT OAuth 登录，请使用添加 OAuth 账号。")
    for key in ("id_token", "access_token", "refresh_token"):
        if not isinstance(tokens.get(key), str) or not tokens[key].strip():
            raise CodexOAuthError(f"本机 Codex 凭据缺少有效的 tokens.{key}。")
    if tokens.get("account_id") is not None and not isinstance(tokens["account_id"], str):
        raise CodexOAuthError("本机 Codex 凭据的 account_id 无效。")
    tokens, profile = _validate_auth(payload)
    if profile["account_id"] and profile["account_id"] != tokens["account_id"]:
        raise CodexOAuthError("本机 Codex 凭据中的账号信息不一致。")
    claims = _decode_jwt(tokens["access_token"])
    id_subject = _decode_jwt(tokens["id_token"]).get("sub")
    if id_subject and claims.get("sub") and id_subject != claims["sub"]:
        raise CodexOAuthError("本机 Codex 访问令牌与登录用户不一致。")
    access_auth = claims.get("https://api.openai.com/auth")
    if isinstance(access_auth, dict) and access_auth.get("chatgpt_account_id") not in (None, tokens["account_id"]):
        raise CodexOAuthError("本机 Codex 访问令牌与登录账号不一致。")
    expires_at = claims.get("exp")
    if type(expires_at) is not int:
        raise CodexOAuthError("本机 Codex 访问令牌缺少有效的过期时间。")
    if expires_at <= int(time.time()):
        raise CodexOAuthError(
            "本机 Codex 访问令牌已过期。请先在 Codex 中完成一次正常请求后重试，"
            "或在 AgentPark 添加 OAuth 账号重新登录。"
        )
    return tokens, profile


def _local_credential() -> tuple[dict, Path]:
    payload, source = _read_local_auth()
    tokens, _profile = _validate_source(payload)
    credential = {"auth_mode": "chatgpt", "tokens": {
        key: tokens[key] for key in ("id_token", "access_token", "refresh_token", "account_id")
    }}
    if isinstance(payload.get("last_refresh"), str):
        credential["last_refresh"] = payload["last_refresh"]
    return credential, source


def local_recovery_credential(current: dict, *, rejected_access_token: str | None) -> dict:
    candidate, _ = _local_credential()
    if not same_codex_account(current, candidate):
        raise CodexOAuthError("本机 Codex 登录的是其他账号或工作区。")
    access_token = candidate["tokens"]["access_token"]
    if access_token == rejected_access_token or (
        access_token == current["tokens"]["access_token"]
        and candidate["tokens"]["refresh_token"] == current["tokens"]["refresh_token"]
    ):
        raise CodexOAuthError("本机 Codex 没有可替换的授权凭据。")
    return candidate


def import_local_codex_account() -> dict:
    credential, source = _local_credential()
    account_id = save_codex_login(credential, activate=False)
    return {"accountId": account_id, "sourcePath": str(source)}


def sync_local_codex_credentials(*, account_id: str | None = None) -> dict:
    """Update the selected/default account, or import the first OAuth account.

    Codex remains untouched. This deliberately does not refresh either token,
    make a model request, change a different active account, or watch the file.
    """
    def sync_locked() -> dict:
        credential, source = _local_credential()
        current = get_account("openai", account_id)
        if account_id and current is None:
            raise CodexOAuthError("要同步的 AgentPark 账号已不存在，请重新加载账号列表。")
        if current is not None:
            if current.kind != "oauth":
                raise CodexOAuthError("当前 AgentPark 账号不是 OAuth 账号，请先选择 OAuth 账号。")
            if not same_codex_account(current.credential, credential):
                raise CodexOAuthError(
                    "本机 Codex 登录账号与当前 AgentPark 账号不一致，未修改凭据。"
                    "请使用「导入本机 Codex 账号」，或选择匹配的账号后同步。"
                )
        selected_id = _write_auth(credential, account_id=current.id if current else None)
        return {"accountId": selected_id, "sourcePath": str(source)}

    # Match the lock used by AgentPark's normal OAuth refresh path.
    return run_with_interprocess_lock(f"{provider_auth_dir('openai')}.lock", sync_locked)


def _preserve_existing_local_token(target_account_id: str) -> None:
    """Save rotated tokens from an existing local auth.json back into its matching AgentPark account."""
    try:
        existing_credential, _ = _local_credential()
    except CodexOAuthError:
        return
    for item in list_accounts("openai"):
        if item["kind"] != "oauth" or item["id"] == target_account_id:
            continue
        stored = get_account("openai", item["id"])
        if stored is None:
            continue
        try:
            if same_codex_account(stored.credential, existing_credential):
                _write_auth(existing_credential, account_id=stored.id, activate=False)
                return
        except CodexOAuthError:
            continue


def apply_local_codex_account(*, account_id: str | None = None) -> dict:
    """Activate an AgentPark OpenAI OAuth account and atomically write it to local Codex auth.json."""
    def apply_locked() -> dict:
        codex_home = _codex_home_for_file_store()
        account = get_account("openai", account_id)
        if account is None:
            raise CodexOAuthError("未找到要写入本机 Codex 的账号，请重新加载账号列表。")
        if account.kind != "oauth":
            raise CodexOAuthError("所选账号不是 Codex OAuth 账号，无法写入本机 Codex。")
        tokens, _profile = _validate_auth(account.credential)
        _preserve_existing_local_token(account.id)
        payload: dict[str, object] = {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": str(tokens["id_token"]),
                "access_token": str(tokens["access_token"]),
                "refresh_token": str(tokens["refresh_token"]),
                "account_id": str(tokens["account_id"]),
            },
        }
        last_refresh = account.credential.get("last_refresh")
        if isinstance(last_refresh, str) and last_refresh.strip():
            payload["last_refresh"] = last_refresh.strip()
        target = codex_home / "auth.json"
        try:
            atomic_write_text(
                str(target),
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            if os.name != "nt":
                os.chmod(target, 0o600)
        except OSError as exc:
            raise CodexOAuthError(f"写入本机 Codex 凭据失败：{exc}") from exc
        set_active_account("openai", account.id)
        return {"accountId": account.id, "targetPath": str(target)}

    return run_with_interprocess_lock(f"{provider_auth_dir('openai')}.lock", apply_locked)
