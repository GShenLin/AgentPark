"""Unified bidirectional sync between AgentPark's .auth store and host CLI credential files."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable
import time

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from .ark_cli import (
    ArkOAuthError,
    apply_ark_local_account,
    read_ark_local_for_sync,
)
from .codex_accounts import CodexOAuthError
from .codex_credential_sync import (
    apply_local_codex_account,
    import_local_codex_account,
    sync_local_codex_credentials,
)
from .deepseek_oauth import DeepSeekOAuthError, fetch_profile as fetch_deepseek_profile
from .doubao_cli_auth import (
    DoubaoCliAuthError,
    apply_doubao_cli_local_account,
    login_manager as doubao_cli_login_manager,
    read_doubao_cli_local_for_sync,
)
from .dsh_credentials_yaml import (
    DEEPSEEK_ACCOUNT_KEY,
    DEFAULT_DEEPSEEK_ISSUER,
    DshCredentialsError,
    dsh_credentials_path,
    extract_deepseek_account_grant,
    read_dsh_credentials,
    write_dsh_credentials,
)
from .kimi_oauth import _jwt_identity as kimi_jwt_identity
from .store import (
    AuthStoreError,
    StoredAccount,
    get_account,
    list_accounts,
    provider_auth_dir,
    save_account,
    set_active_account,
    update_account_credential,
)


class LocalCliSyncError(RuntimeError):
    """Raised when reading, matching, or writing a host CLI credential fails."""


def _epoch_seconds(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return 0
    ts = float(value)
    if ts > 1e12:
        ts /= 1000.0
    return int(ts)


def _decode_jwt_claims(token: str) -> dict[str, Any]:
    parts = str(token or "").split(".")
    if len(parts) != 3 or not parts[1]:
        return {}
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        parsed = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return {}


def _read_json_object(path: Path, *, missing_message: str, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LocalCliSyncError(missing_message) from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LocalCliSyncError(f"无法读取本机 {label} 凭据文件（{path.name}），请检查文件权限和 JSON 格式。") from exc
    if not isinstance(parsed, dict):
        raise LocalCliSyncError(f"本机 {label} 凭据文件（{path.name}）必须是 JSON 对象。")
    return parsed


def _read_optional_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _write_secure_json(path: Path, payload: dict[str, Any], *, label: str) -> None:
    try:
        atomic_write_text(
            str(path),
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if os.name != "nt":
            os.chmod(path, 0o600)
    except OSError as exc:
        raise LocalCliSyncError(f"写入本机 {label} 凭据失败：{exc}") from exc


def _normalize_identity(value: str) -> str:
    return str(value or "").strip().lower()


def _matches_stored(account: StoredAccount, identity: str, email: str = "") -> bool:
    candidates = {
        _normalize_identity(account.identity),
        _normalize_identity(str(account.credential.get("identity") or "")),
        _normalize_identity(str(account.credential.get("email") or "")),
    }
    candidates.discard("")
    incoming = {_normalize_identity(identity), _normalize_identity(email)}
    incoming.discard("")
    return bool(candidates & incoming)


class _FileCliSyncAdapter:
    """Shared import / sync / apply lifecycle for file-backed host CLI credentials."""

    target_id: str
    provider_id: str
    label: str

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        """Return (stored_credential, stable_identity, email, source_path)."""
        raise NotImplementedError

    def write_local(self, account: StoredAccount) -> Path:
        """Write stored account credential to host CLI files and return primary target path."""
        raise NotImplementedError

    def _lock_path(self) -> str:
        return f"{provider_auth_dir(self.provider_id)}.lock"

    _matches_stored = staticmethod(_matches_stored)

    def _find_matching_account(self, identity: str, email: str) -> StoredAccount | None:
        for item in list_accounts(self.provider_id):
            if item["kind"] != "oauth":
                continue
            stored = get_account(self.provider_id, item["id"])
            if stored is not None and self._matches_stored(stored, identity, email):
                return stored
        return None

    def _preserve_existing_local(self, target_account_id: str) -> None:
        try:
            credential, identity, email, _source = self.read_local()
        except LocalCliSyncError:
            return
        matched = self._find_matching_account(identity, email)
        if matched is not None and matched.id != target_account_id:
            update_account_credential(self.provider_id, matched.id, credential)

    def import_local(self) -> dict[str, str]:
        def run() -> dict[str, str]:
            credential, identity, email, source = self.read_local()
            matched = self._find_matching_account(identity, email)
            if matched is not None:
                updated = update_account_credential(self.provider_id, matched.id, credential)
                return {"accountId": updated.id, "sourcePath": str(source)}
            saved = save_account(
                self.provider_id,
                kind="oauth",
                credential=credential,
                identity=identity,
                alias=email if email and email != identity else "",
                activate=False,
            )
            return {"accountId": saved.id, "sourcePath": str(source)}

        return run_with_interprocess_lock(self._lock_path(), run)

    def sync_local(self, *, account_id: str | None = None) -> dict[str, str]:
        def run() -> dict[str, str]:
            credential, identity, email, source = self.read_local()
            current = get_account(self.provider_id, account_id)
            if account_id and current is None:
                raise LocalCliSyncError("要同步的 AgentPark 账号已不存在，请重新加载账号列表。")
            if current is not None:
                if current.kind != "oauth":
                    raise LocalCliSyncError("当前 AgentPark 账号不是 OAuth 账号，请先选择 OAuth 账号。")
                if not self._matches_stored(current, identity, email):
                    raise LocalCliSyncError(
                        f"本机 {self.label} 登录账号与当前 AgentPark 账号不一致，未修改凭据。"
                        f"请使用「导入本机账号」，或选择匹配的账号后同步。"
                    )
                updated = update_account_credential(self.provider_id, current.id, credential)
                return {"accountId": updated.id, "sourcePath": str(source)}
            saved = save_account(
                self.provider_id,
                kind="oauth",
                credential=credential,
                identity=identity,
                alias=email if email and email != identity else "",
                activate=True,
            )
            return {"accountId": saved.id, "sourcePath": str(source)}

        return run_with_interprocess_lock(self._lock_path(), run)

    def apply_local(self, *, account_id: str | None = None) -> dict[str, str]:
        def run() -> dict[str, str]:
            account = get_account(self.provider_id, account_id)
            if account is None:
                raise LocalCliSyncError(f"未找到要写入本机 {self.label} 的账号，请重新加载账号列表。")
            if account.kind != "oauth":
                raise LocalCliSyncError(f"所选账号不是 OAuth 账号，无法写入本机 {self.label}。")
            self._preserve_existing_local(account.id)
            target = self.write_local(account)
            set_active_account(self.provider_id, account.id)
            return {"accountId": account.id, "targetPath": str(target)}

        return run_with_interprocess_lock(self._lock_path(), run)


class _ClaudeCliSyncAdapter(_FileCliSyncAdapter):
    target_id = "claude"
    provider_id = "anthropic"
    label = "Claude Code"

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        home = Path.home()
        cred_path = home / ".claude" / ".credentials.json"
        profile_path = home / ".claude.json"
        cred_doc = _read_json_object(
            cred_path,
            missing_message=(
                f"未找到 {cred_path}。读取位置是运行 AgentPark 服务的设备和系统用户，"
                "请确认该用户的 Claude Code 已登录并保存了凭据文件。"
            ),
            label=self.label,
        )
        oauth = cred_doc.get("claudeAiOauth")
        if not isinstance(oauth, dict):
            raise LocalCliSyncError("本机 Claude Code 凭据文件缺少 claudeAiOauth 字段。")
        access = str(oauth.get("accessToken") or "").strip()
        refresh = str(oauth.get("refreshToken") or "").strip()
        if not access:
            raise LocalCliSyncError("本机 Claude Code 凭据缺少 accessToken。")
        expires_at = _epoch_seconds(oauth.get("expiresAt"))
        if expires_at and expires_at <= int(time.time()) and not refresh:
            raise LocalCliSyncError("本机 Claude Code 访问令牌已过期且缺少 refreshToken，请重新登录。")

        profile_doc = _read_optional_json_object(profile_path)
        oauth_account = profile_doc.get("oauthAccount") if isinstance(profile_doc.get("oauthAccount"), dict) else {}
        email = str(oauth_account.get("emailAddress") or "").strip().lower()
        account_uuid = str(oauth_account.get("accountUuid") or oauth_account.get("uuid") or "").strip()
        identity = account_uuid or email or str(oauth_account.get("displayName") or "").strip()
        if not identity:
            identity = f"claude-{hashlib.sha256((refresh or access).encode('utf-8')).hexdigest()[:8]}"

        credential: dict[str, Any] = {
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": expires_at or int(time.time()) + 3600,
            "identity": identity,
            "email": email,
        }
        cli_meta = {
            key: oauth[key]
            for key in ("scopes", "subscriptionType", "rateLimitTier")
            if key in oauth and oauth[key] is not None
        }
        if cli_meta:
            credential["cliOauthMeta"] = cli_meta
        if oauth_account:
            credential["cliAccountProfile"] = dict(oauth_account)
        return credential, identity, email, cred_path

    def write_local(self, account: StoredAccount) -> Path:
        cred = account.credential
        access = str(cred.get("accessToken") or "").strip()
        refresh = str(cred.get("refreshToken") or "").strip()
        if not access:
            raise LocalCliSyncError("所选 Claude OAuth 账号缺少 accessToken，无法写入本机。")
        expires_at = _epoch_seconds(cred.get("expiresAt"))
        expires_ms = expires_at * 1000 if expires_at else int(time.time() + 3600) * 1000

        home = Path.home()
        cred_path = home / ".claude" / ".credentials.json"
        cred_doc = _read_optional_json_object(cred_path)
        cli_meta = cred.get("cliOauthMeta") if isinstance(cred.get("cliOauthMeta"), dict) else {}
        oauth_payload: dict[str, Any] = {
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": expires_ms,
            "scopes": cli_meta.get("scopes") or ["user:inference", "user:profile"],
        }
        for key in ("subscriptionType", "rateLimitTier"):
            if cli_meta.get(key) is not None:
                oauth_payload[key] = cli_meta[key]
        cred_doc["claudeAiOauth"] = oauth_payload
        _write_secure_json(cred_path, cred_doc, label=self.label)

        profile_path = home / ".claude.json"
        profile_doc = _read_optional_json_object(profile_path)
        stored_profile = cred.get("cliAccountProfile") if isinstance(cred.get("cliAccountProfile"), dict) else None
        email = str(cred.get("email") or "").strip().lower()
        identity = str(cred.get("identity") or account.identity or "").strip()
        if stored_profile:
            profile_doc["oauthAccount"] = dict(stored_profile)
            _write_secure_json(profile_path, profile_doc, label=self.label)
        elif email or identity:
            next_profile: dict[str, Any] = {}
            if email:
                next_profile["emailAddress"] = email
            if identity and identity != email:
                next_profile["accountUuid"] = identity
            profile_doc["oauthAccount"] = next_profile
            _write_secure_json(profile_path, profile_doc, label=self.label)
        return cred_path


class _KimiCliSyncAdapter(_FileCliSyncAdapter):
    target_id = "kimi_cli"
    provider_id = "kimi"
    label = "Kimi Code CLI"

    @staticmethod
    def _find_cred_file(cred_dir: Path) -> Path | None:
        if not cred_dir.is_dir():
            return None
        files = sorted(p for p in cred_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json")
        return files[0] if files else None

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        cred_dir = Path.home() / ".kimi" / "credentials"
        cred_file = self._find_cred_file(cred_dir)
        if cred_file is None:
            raise LocalCliSyncError(
                f"未找到 {cred_dir} 下的凭据文件。读取位置是运行 AgentPark 服务的设备和系统用户，"
                "请确认该用户的 Kimi Code CLI 已登录。"
            )
        payload = _read_json_object(cred_file, missing_message=f"未找到 {cred_file}。", label=self.label)
        access = str(payload.get("access_token") or "").strip()
        refresh = str(payload.get("refresh_token") or "").strip()
        if not access and not refresh:
            raise LocalCliSyncError("本机 Kimi Code CLI 凭据缺少 access_token 和 refresh_token。")
        expires_at = _epoch_seconds(payload.get("expires_at") or payload.get("expiresAt"))
        jwt_identity, jwt_email = kimi_jwt_identity(access, refresh)
        email = str(payload.get("email") or jwt_email or "").strip().lower()
        identity = str(jwt_identity or email or payload.get("account") or cred_file.stem).strip()

        credential: dict[str, Any] = {
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": expires_at or int(time.time()) + 3600,
            "identity": identity,
            "email": email,
            "cliFileName": cred_file.name,
        }
        if isinstance(payload.get("scope"), str) and payload["scope"].strip():
            credential["cliScope"] = payload["scope"].strip()
        if isinstance(payload.get("token_type"), str) and payload["token_type"].strip():
            credential["cliTokenType"] = payload["token_type"].strip()
        return credential, identity, email, cred_file

    def write_local(self, account: StoredAccount) -> Path:
        cred = account.credential
        access = str(cred.get("accessToken") or "").strip()
        refresh = str(cred.get("refreshToken") or "").strip()
        if not access and not refresh:
            raise LocalCliSyncError("所选 Kimi OAuth 账号缺少令牌，无法写入本机。")
        cred_dir = Path.home() / ".kimi" / "credentials"
        existing = self._find_cred_file(cred_dir)
        stored_name = str(cred.get("cliFileName") or "").strip()
        if existing is not None:
            target = existing
        elif stored_name and "/" not in stored_name and "\\" not in stored_name and stored_name.endswith(".json"):
            target = cred_dir / stored_name
        else:
            target = cred_dir / "kimi-code.json"
        expires_at = _epoch_seconds(cred.get("expiresAt"))
        payload: dict[str, Any] = {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": float(expires_at or int(time.time()) + 3600),
            "scope": str(cred.get("cliScope") or "kimi-code"),
            "token_type": str(cred.get("cliTokenType") or "Bearer"),
        }
        email = str(cred.get("email") or "").strip().lower()
        if email:
            payload["email"] = email
        _write_secure_json(target, payload, label=self.label)
        return target


class _GeminiCliSyncAdapter(_FileCliSyncAdapter):
    target_id = "gemini_cli"
    provider_id = "gemini-cli"
    label = "Gemini CLI"

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        gemini_dir = Path.home() / ".gemini"
        oauth_path = gemini_dir / "oauth_creds.json"
        accounts_path = gemini_dir / "google_accounts.json"
        oauth_doc = _read_json_object(
            oauth_path,
            missing_message=(
                f"未找到 {oauth_path}。当前 Gemini CLI 可能未登录，或使用系统密钥链存储凭据，无法直接导出文件凭据。"
            ),
            label=self.label,
        )
        has_token = any(
            isinstance(oauth_doc.get(k), str) and oauth_doc[k].strip()
            for k in ("access_token", "refresh_token", "id_token")
        )
        if not has_token:
            raise LocalCliSyncError("本机 Gemini CLI oauth_creds.json 缺少有效的 OAuth 令牌。")

        accounts_doc = _read_optional_json_object(accounts_path)
        email = str(accounts_doc.get("active") or "").strip().lower()
        if not email:
            claims = _decode_jwt_claims(str(oauth_doc.get("id_token") or ""))
            email = str(claims.get("email") or "").strip().lower()
        identity = email
        if not identity:
            seed = str(oauth_doc.get("refresh_token") or oauth_doc.get("access_token") or "")
            identity = f"gemini-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}"

        credential = {"oauthCreds": dict(oauth_doc), "email": email, "identity": identity}
        return credential, identity, email, oauth_path

    def write_local(self, account: StoredAccount) -> Path:
        oauth_creds = account.credential.get("oauthCreds")
        if not isinstance(oauth_creds, dict) or not oauth_creds:
            raise LocalCliSyncError("所选 Gemini CLI 账号缺少 oauthCreds 数据，无法写入本机。")
        gemini_dir = Path.home() / ".gemini"
        oauth_path = gemini_dir / "oauth_creds.json"
        _write_secure_json(oauth_path, dict(oauth_creds), label=self.label)

        email = str(account.credential.get("email") or account.alias or account.identity or "").strip()
        if email:
            accounts_path = gemini_dir / "google_accounts.json"
            accounts_doc = _read_optional_json_object(accounts_path)
            previous_active = str(accounts_doc.get("active") or "").strip()
            old_list = [
                str(item).strip()
                for item in (accounts_doc.get("old") if isinstance(accounts_doc.get("old"), list) else [])
                if isinstance(item, str) and item.strip()
            ]
            if previous_active and previous_active != email and previous_active not in old_list:
                old_list.append(previous_active)
            old_list = [item for item in old_list if item != email]
            accounts_doc["active"] = email
            accounts_doc["old"] = old_list
            _write_secure_json(accounts_path, accounts_doc, label=self.label)
        return oauth_path


class _QwenCliSyncAdapter(_FileCliSyncAdapter):
    target_id = "qwen_code"
    provider_id = "qwen-code"
    label = "Qwen Code"

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        oauth_path = Path.home() / ".qwen" / "oauth_creds.json"
        oauth_doc = _read_json_object(
            oauth_path,
            missing_message=(
                f"未找到 {oauth_path}。读取位置是运行 AgentPark 服务的设备和系统用户，"
                "请确认该用户的 Qwen Code 已登录。"
            ),
            label=self.label,
        )
        has_token = any(
            isinstance(oauth_doc.get(k), str) and oauth_doc[k].strip()
            for k in ("access_token", "refresh_token")
        )
        if not has_token:
            raise LocalCliSyncError("本机 Qwen Code oauth_creds.json 缺少有效的 OAuth 令牌。")
        claims = _decode_jwt_claims(str(oauth_doc.get("id_token") or oauth_doc.get("access_token") or ""))
        email = str(oauth_doc.get("email") or claims.get("email") or "").strip().lower()
        identity = str(
            email
            or claims.get("sub")
            or oauth_doc.get("resource_url")
            or f"qwen-{hashlib.sha256(str(oauth_doc.get('refresh_token') or oauth_doc.get('access_token')).encode('utf-8')).hexdigest()[:8]}"
        ).strip()
        credential = {"oauthCreds": dict(oauth_doc), "email": email, "identity": identity}
        return credential, identity, email, oauth_path

    def write_local(self, account: StoredAccount) -> Path:
        oauth_creds = account.credential.get("oauthCreds")
        if not isinstance(oauth_creds, dict) or not oauth_creds:
            raise LocalCliSyncError("所选 Qwen Code 账号缺少 oauthCreds 数据，无法写入本机。")
        oauth_path = Path.home() / ".qwen" / "oauth_creds.json"
        _write_secure_json(oauth_path, dict(oauth_creds), label=self.label)
        return oauth_path


class _DeepSeekCliSyncAdapter(_FileCliSyncAdapter):
    target_id = "deepseek_harness"
    provider_id = "deepseek"
    label = "DeepSeek Harness"

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        cred_path = dsh_credentials_path()
        if not cred_path.is_file():
            raise LocalCliSyncError(
                f"未找到 {cred_path}。读取位置是运行 AgentPark 服务的设备和系统用户，"
                "请确认该用户的 DeepSeek Harness（dsh）已登录账号。"
            )
        try:
            doc = read_dsh_credentials(cred_path)
        except DshCredentialsError as exc:
            raise LocalCliSyncError(f"无法解析本机 DeepSeek Harness 凭据文件（{cred_path.name}）：{exc}") from exc
        grant = extract_deepseek_account_grant(doc)
        if not grant:
            raise LocalCliSyncError("本机 DeepSeek Harness 凭据文件缺少已登录的 deepseek-account-platform 账号授权。")
        token = grant["token"]
        issuer = grant["issuer"]
        profile = {"id": "", "name": "", "contact": "", "email": ""}
        try:
            profile = fetch_deepseek_profile(token, origin=issuer, timeout=8.0)
        except DeepSeekOAuthError:
            pass
        identity = profile["id"] or profile["contact"] or f"deepseek-{hashlib.sha256(token.encode('utf-8')).hexdigest()[:8]}"
        email = profile["email"] or profile["contact"]
        credential: dict[str, Any] = {
            "accessToken": token,
            "issuer": issuer,
            "identity": identity,
            "email": profile["email"],
            "name": profile["name"],
            "contact": profile["contact"],
        }
        return credential, identity, profile["name"] or email, cred_path

    def write_local(self, account: StoredAccount) -> Path:
        token = str(account.credential.get("accessToken") or "").strip()
        if not token:
            raise LocalCliSyncError("所选 DeepSeek OAuth 账号缺少 accessToken，无法写入本机。")
        issuer = str(account.credential.get("issuer") or DEFAULT_DEEPSEEK_ISSUER).strip().rstrip("/")
        cred_path = dsh_credentials_path()
        try:
            doc = read_dsh_credentials(cred_path) if cred_path.is_file() else {"version": 1, "refs": {}, "records": {}}
        except DshCredentialsError as exc:
            raise LocalCliSyncError(f"无法读取现有 {cred_path.name}：{exc}") from exc
        records = dict(doc.get("records") or {})
        records[DEEPSEEK_ACCOUNT_KEY] = {
            "kind": "grant",
            "payload": {
                "version": 1,
                "token": token,
                "issuer": issuer,
            },
        }
        doc["version"] = 1
        doc["records"] = records
        try:
            write_dsh_credentials(cred_path, doc)
        except OSError as exc:
            raise LocalCliSyncError(f"写入本机 DeepSeek Harness 凭据失败：{exc}") from exc
        return cred_path


class _ArkCliSyncAdapter(_FileCliSyncAdapter):
    target_id = "ark_cli"
    provider_id = "doubao"
    label = "火山方舟 Ark CLI"

    @staticmethod
    def _matches_stored(account: StoredAccount, identity: str, email: str = "") -> bool:
        return account.credential.get("trn") == identity

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        try:
            return read_ark_local_for_sync()
        except ArkOAuthError as exc:
            raise LocalCliSyncError(str(exc)) from exc

    def write_local(self, account: StoredAccount) -> Path:
        try:
            return apply_ark_local_account(account)
        except ArkOAuthError as exc:
            raise LocalCliSyncError(str(exc)) from exc


class _DoubaoCliSyncAdapter(_FileCliSyncAdapter):
    target_id = "doubao_cli"
    provider_id = "doubao-cli"
    label = "豆包 CLI"

    def read_local(self) -> tuple[dict[str, Any], str, str, Path]:
        try:
            return read_doubao_cli_local_for_sync()
        except DoubaoCliAuthError as exc:
            raise LocalCliSyncError(str(exc)) from exc

    def write_local(self, account: StoredAccount) -> Path:
        try:
            return apply_doubao_cli_local_account(account)
        except DoubaoCliAuthError as exc:
            raise LocalCliSyncError(str(exc)) from exc


_TARGET_TO_PROVIDER: dict[str, str] = {
    "codex": "openai",
    "claude": "anthropic",
    "kimi_cli": "kimi",
    "gemini_cli": "gemini-cli",
    "qwen_code": "qwen-code",
    "deepseek_harness": "deepseek",
    "ark_cli": "doubao",
    "doubao_cli": "doubao-cli",
}

_FILE_ADAPTERS: dict[str, _FileCliSyncAdapter] = {
    adapter.target_id: adapter
    for adapter in (
        _ClaudeCliSyncAdapter(),
        _KimiCliSyncAdapter(),
        _GeminiCliSyncAdapter(),
        _QwenCliSyncAdapter(),
        _DeepSeekCliSyncAdapter(),
        _ArkCliSyncAdapter(),
        _DoubaoCliSyncAdapter(),
    )
}


def provider_id_for_local_target(target_id: str) -> str:
    provider_id = _TARGET_TO_PROVIDER.get(target_id)
    if provider_id is None:
        raise KeyError(f"Unknown local native account target: {target_id}")
    return provider_id


def _dispatch(
    target_id: str,
    *,
    codex_fn: Callable[[], dict],
    adapter_fn: Callable[[_FileCliSyncAdapter], dict],
) -> dict:
    if target_id == "codex":
        try:
            return codex_fn()
        except (CodexOAuthError, AuthStoreError) as exc:
            raise LocalCliSyncError(str(exc)) from exc
    adapter = _FILE_ADAPTERS.get(target_id)
    if adapter is None:
        raise KeyError(f"Unknown local native account target: {target_id}")
    try:
        return adapter_fn(adapter)
    except AuthStoreError as exc:
        raise LocalCliSyncError(str(exc)) from exc


def import_local_cli_account(target_id: str) -> dict:
    return _dispatch(
        target_id,
        codex_fn=import_local_codex_account,
        adapter_fn=lambda adapter: adapter.import_local(),
    )


def sync_local_cli_credentials(target_id: str, *, account_id: str | None = None) -> dict:
    return _dispatch(
        target_id,
        codex_fn=lambda: sync_local_codex_credentials(account_id=account_id),
        adapter_fn=lambda adapter: adapter.sync_local(account_id=account_id),
    )


def apply_local_cli_account(target_id: str, *, account_id: str | None = None) -> dict:
    return _dispatch(
        target_id,
        codex_fn=lambda: apply_local_codex_account(account_id=account_id),
        adapter_fn=lambda adapter: adapter.apply_local(account_id=account_id),
    )


def start_local_cli_login(target_id: str) -> dict:
    if target_id == "doubao_cli":
        try:
            return doubao_cli_login_manager.start()
        except DoubaoCliAuthError as exc:
            raise LocalCliSyncError(str(exc)) from exc
    if target_id not in _TARGET_TO_PROVIDER:
        raise KeyError(f"Unknown local native account target: {target_id}")
    raise LocalCliSyncError(f"目标 '{target_id}' 不支持直接拉起本机 CLI 登录窗口，请使用浏览器 OAuth 登录或手动导入本机凭据。")


__all__ = [
    "LocalCliSyncError",
    "apply_local_cli_account",
    "import_local_cli_account",
    "provider_id_for_local_target",
    "start_local_cli_login",
    "sync_local_cli_credentials",
]
