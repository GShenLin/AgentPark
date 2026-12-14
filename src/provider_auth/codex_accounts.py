"""Identity checks and persistence for AgentPark's Codex OAuth accounts."""

from __future__ import annotations

import base64
import json

from src.file_transaction import run_with_interprocess_lock
from .store import get_account, list_accounts, provider_auth_dir, save_account, set_active_account, update_account_credential


class CodexOAuthError(RuntimeError):
    pass


def auth_json_path() -> str:
    return provider_auth_dir("openai")


def _decode_jwt(token: str) -> dict:
    parts = str(token or "").split(".")
    if len(parts) != 3 or not parts[1]:
        raise CodexOAuthError("OAuth token is not a valid JWT.")
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CodexOAuthError("OAuth token contains invalid JWT claims.") from exc
    if not isinstance(payload, dict):
        raise CodexOAuthError("OAuth token JWT claims must be an object.")
    return payload


def _token_profile(id_token: str) -> dict:
    claims = _decode_jwt(id_token)
    profile = claims.get("https://api.openai.com/profile")
    auth = claims.get("https://api.openai.com/auth")
    profile = profile if isinstance(profile, dict) else {}
    auth = auth if isinstance(auth, dict) else {}
    return {
        "email": str(claims.get("email") or profile.get("email") or "").strip(),
        "plan_type": str(auth.get("chatgpt_plan_type") or "").strip(),
        "account_id": str(auth.get("chatgpt_account_id") or "").strip(),
    }


def _validate_auth(payload: dict) -> tuple[dict, dict]:
    if str(payload.get("auth_mode") or "").strip().lower() != "chatgpt":
        raise CodexOAuthError("Codex auth.json does not contain ChatGPT OAuth authorization.")
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        raise CodexOAuthError("Codex auth.json is missing OAuth tokens.")
    for key in ("id_token", "access_token", "refresh_token"):
        if not str(tokens.get(key) or "").strip():
            raise CodexOAuthError(f"Codex auth.json is missing tokens.{key}.")
    profile = _token_profile(str(tokens["id_token"]))
    account_id = str(tokens.get("account_id") or profile["account_id"] or "").strip()
    if not account_id:
        raise CodexOAuthError("Codex auth.json is missing the ChatGPT account id.")
    tokens["account_id"] = account_id
    return tokens, profile


def _write_auth(payload: dict, *, account_id: str | None = None, activate: bool = True) -> str:
    tokens, profile = _validate_auth(payload)
    identity = str(profile.get("email") or tokens["account_id"])
    if account_id:
        return update_account_credential("openai", account_id, payload).id
    return save_account(
        "openai",
        kind="oauth",
        credential=payload,
        identity=identity,
        activate=activate,
    ).id


def same_codex_account(left: dict, right: dict) -> bool:
    left_tokens, left_profile = _validate_auth(left)
    right_tokens, right_profile = _validate_auth(right)
    if left_tokens["account_id"] != right_tokens["account_id"]:
        return False
    left_subject = _decode_jwt(left_tokens["id_token"]).get("sub")
    right_subject = _decode_jwt(right_tokens["id_token"]).get("sub")
    if left_subject and right_subject and left_subject != right_subject:
        return False
    if left_profile["email"] and right_profile["email"]:
        return left_profile["email"] == right_profile["email"]
    return isinstance(left_subject, str) and bool(left_subject) and left_subject == right_subject


def save_codex_login(payload: dict, *, activate: bool) -> str:
    """Save a login under the refresh lock without replacing another identity."""
    tokens, profile = _validate_auth(payload)

    def save_locked() -> str:
        accounts = list_accounts("openai")
        for item in accounts:
            if item["kind"] != "oauth":
                continue
            account = get_account("openai", item["id"])
            if account is not None and same_codex_account(account.credential, payload):
                selected = _write_auth(payload, account_id=account.id)
                if activate:
                    set_active_account("openai", selected)
                return selected
        identity = profile["email"] or tokens["account_id"]
        if any(item["identity"] == identity for item in accounts):
            identity = f"{identity} ({tokens['account_id'][-8:]})"
        return save_account(
            "openai", kind="oauth", credential=payload, identity=identity,
            activate=activate, create_only=True,
        ).id

    return run_with_interprocess_lock(f"{provider_auth_dir('openai')}.lock", save_locked)
