from __future__ import annotations

from src.providers.curl_transport import CurlHttpTransport, CurlHttpError, CurlTransportError
import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from src.file_transaction import run_with_interprocess_lock
from .codex_accounts import (
    CodexOAuthError, _decode_jwt, _token_profile, _validate_auth, _write_auth, auth_json_path, save_codex_login,
)
from .codex_credential_sync import local_recovery_credential
from .store import (
    AuthStoreError,
    get_account,
    get_active_account_id,
    list_accounts,
    list_custom_endpoints,
    provider_auth_dir,
)


ISSUER = "https://auth.openai.com"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
RESPONSES_BASE_URL = "https://chatgpt.com/backend-api/codex"
CALLBACK_PORTS = (1455, 1457)
REFRESH_MARGIN_SECONDS = 300


class CodexRefreshRejected(CodexOAuthError):
    """The token endpoint rejected the refresh grant."""


class CodexRecoveryError(CodexOAuthError):
    """Safe to display when a rejected grant cannot be recovered locally."""


@dataclass(frozen=True)
class CodexCredentials:
    access_token: str
    account_id: str
    expires_at: int | None


def _read_auth(account_id: str | None = None) -> tuple[dict, str]:
    try:
        account = get_account("openai", account_id)
        if account_id is None and (account is None or account.kind != "oauth"):
            oauth_entry = next(
                (item for item in list_accounts("openai") if item.get("kind") == "oauth"),
                None,
            )
            account = get_account("openai", str(oauth_entry["id"])) if oauth_entry else None
    except AuthStoreError as exc:
        raise CodexOAuthError(str(exc)) from exc
    if account is None or account.kind != "oauth":
        raise CodexOAuthError(f"OpenAI official authorization was not found in {auth_json_path()}.")
    payload = account.credential
    if not isinstance(payload, dict):
        raise CodexOAuthError("OpenAI official authorization must be a JSON object.")
    return payload, account.id


def _expires_at(access_token: str) -> int | None:
    value = _decode_jwt(access_token).get("exp")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _refresh_grant_rejected(error: CurlHttpError) -> bool:
    if error.status_code == 401:
        return True
    if error.status_code not in (400, 403):
        return False
    try:
        body = json.loads(error.content)
    except (ValueError, UnicodeError):
        return False
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, dict):
        code = code.get("code")
    return code in (
        "invalid_grant", "invalid_refresh_token", "refresh_token_invalidated",
        "refresh_token_expired", "refresh_token_reused", "refresh_token_revoked", "token_revoked",
    )


def _request_json(url: str, *, data: dict, form: bool = False, timeout: float = 30) -> dict:
    body = urllib.parse.urlencode(data).encode("utf-8") if form else json.dumps(data).encode("utf-8")
    content_type = "application/x-www-form-urlencoded" if form else "application/json"
    request = dict(url=url, body=body, headers={"Content-Type": content_type}, method="POST")
    try:
        response = CurlHttpTransport().request(**request, timeout_sec=timeout).raise_for_status()
        payload = json.loads(response.content.decode("utf-8"))
    except CurlHttpError as exc:
        if data.get("grant_type") == "refresh_token" and _refresh_grant_rejected(exc):
            raise CodexRefreshRejected(f"OpenAI 拒绝了续期请求（HTTP {exc.status_code}）。") from exc
        detail = exc.content.decode("utf-8", errors="replace")[:2000]
        raise CodexOAuthError(f"OpenAI authorization endpoint returned HTTP {exc.status_code}: {detail}") from exc
    except (CurlTransportError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise CodexOAuthError(f"OpenAI authorization request failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise CodexOAuthError("OpenAI authorization endpoint returned an invalid response.")
    return payload


def refresh_authorization(
    *, force: bool = False, account_id: str | None = None, rejected_access_token: str | None = None,
) -> CodexCredentials:
    path = provider_auth_dir("openai")

    def refresh_locked() -> CodexCredentials:
        payload, selected_account_id = _read_auth(account_id)
        tokens, _profile = _validate_auth(payload)
        attempted_access_token = str(tokens["access_token"])
        attempted_refresh_token = str(tokens["refresh_token"])
        expires_at = _expires_at(str(tokens["access_token"]))
        fresh = expires_at is None or expires_at > int(time.time()) + REFRESH_MARGIN_SECONDS
        already_replaced = rejected_access_token is not None and attempted_access_token != rejected_access_token
        if fresh and (already_replaced or (not force and rejected_access_token is None)):
            return CodexCredentials(str(tokens["access_token"]), str(tokens["account_id"]), expires_at)
        try:
            refreshed = _request_json(
                f"{ISSUER}/oauth/token",
                data={"client_id": CLIENT_ID, "grant_type": "refresh_token", "refresh_token": attempted_refresh_token},
            )
        except CodexRefreshRejected as rejection:
            try:
                payload = local_recovery_credential(
                    payload, rejected_access_token=attempted_access_token if force else rejected_access_token,
                )
            except CodexOAuthError as recovery:
                raise CodexRecoveryError(f"{rejection} 自动恢复失败。{recovery}") from recovery
            tokens = payload["tokens"]
        else:
            for key in ("id_token", "access_token", "refresh_token"):
                value = str(refreshed.get(key) or "").strip()
                if value:
                    tokens[key] = value
            payload["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        current_payload, _ = _read_auth(selected_account_id)
        current_tokens, _current_profile = _validate_auth(current_payload)
        if (
            str(current_tokens["access_token"]) != attempted_access_token
            or str(current_tokens["refresh_token"]) != attempted_refresh_token
        ):
            current_expires_at = _expires_at(str(current_tokens["access_token"]))
            return CodexCredentials(
                str(current_tokens["access_token"]),
                str(current_tokens["account_id"]),
                current_expires_at,
            )
        _write_auth(payload, account_id=selected_account_id, activate=False)
        return CodexCredentials(str(tokens["access_token"]), str(tokens["account_id"]), _expires_at(str(tokens["access_token"])))

    return run_with_interprocess_lock(f"{path}.lock", refresh_locked)


def authorization_status() -> dict:
    accounts = list_accounts("openai")
    custom_endpoints = list_custom_endpoints("openai")
    real_active_id = get_active_account_id("openai") or ""
    try:
        payload, oauth_account_id = _read_auth()
        tokens, profile = _validate_auth(payload)
        expires_at = _expires_at(str(tokens["access_token"]))
        return {
            "authorized": True,
            "email": profile["email"],
            "planType": profile["plan_type"],
            "accountIdSuffix": str(tokens["account_id"])[-6:],
            "expiresAt": datetime.fromtimestamp(expires_at, timezone.utc).isoformat().replace("+00:00", "Z") if expires_at else "",
            "needsRefresh": expires_at is not None and expires_at <= int(time.time()) + REFRESH_MARGIN_SECONDS,
            "authPath": auth_json_path(),
            "activeAccountId": real_active_id or oauth_account_id,
            "accounts": accounts,
            "customEndpoints": custom_endpoints,
            "error": "",
        }
    except CodexOAuthError as exc:
        has_oauth = any(item.get("kind") == "oauth" for item in accounts)
        return {
            "authorized": False,
            "email": "",
            "planType": "",
            "accountIdSuffix": "",
            "expiresAt": "",
            "needsRefresh": False,
            "authPath": auth_json_path(),
            "activeAccountId": real_active_id,
            "accounts": accounts,
            "customEndpoints": custom_endpoints,
            "error": str(exc) if has_oauth else "",
        }


class CodexOAuthLoginManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: dict | None = None

    def login_pending(self) -> bool:
        with self._lock:
            return self._session is not None

    def start(self) -> dict:
        with self._lock:
            if self._session and self._session["thread"].is_alive():
                return {"started": False, "authUrl": self._session["auth_url"], "port": self._session["port"]}
            verifier = _base64url(secrets.token_bytes(64))
            state = _base64url(secrets.token_bytes(32))
            server = self._bind_server()
            port = int(server.server_address[1])
            redirect_uri = f"http://localhost:{port}/auth/callback"
            query = urllib.parse.urlencode({
                "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": redirect_uri,
                "scope": "openid profile email offline_access api.connectors.read api.connectors.invoke",
                "code_challenge": _base64url(hashlib.sha256(verifier.encode("ascii")).digest()),
                "code_challenge_method": "S256", "id_token_add_organizations": "true",
                "codex_cli_simplified_flow": "true", "state": state, "originator": "codex_cli_rs",
            })
            auth_url = f"{ISSUER}/oauth/authorize?{query}"
            manager = self

            class CallbackHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    manager._handle_callback(self, redirect_uri, verifier, state)

                def log_message(self, _format, *_args):
                    return

            server.RequestHandlerClass = CallbackHandler
            thread = threading.Thread(target=server.serve_forever, name="openai-oauth-callback", daemon=True)
            self._session = {"server": server, "thread": thread, "auth_url": auth_url, "port": port}
            thread.start()
            return {"started": True, "authUrl": auth_url, "port": port}

    @staticmethod
    def _bind_server() -> ThreadingHTTPServer:
        last_error = None
        for port in CALLBACK_PORTS:
            try:
                return ThreadingHTTPServer(("127.0.0.1", port), BaseHTTPRequestHandler)
            except OSError as exc:
                last_error = exc
        raise CodexOAuthError(f"OpenAI login callback ports {CALLBACK_PORTS} are unavailable: {last_error}")

    def _handle_callback(self, handler: BaseHTTPRequestHandler, redirect_uri: str, verifier: str, state: str) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            oauth_error = str((query.get("error_description") or query.get("error") or [""])[0])
            if oauth_error:
                raise CodexOAuthError(f"OpenAI login was rejected: {oauth_error}")
            if not secrets.compare_digest(str((query.get("state") or [""])[0]), state):
                raise CodexOAuthError("OpenAI login callback state did not match.")
            code = str((query.get("code") or [""])[0])
            if not code:
                raise CodexOAuthError("OpenAI login callback did not include an authorization code.")
            tokens = _request_json(f"{ISSUER}/oauth/token", form=True, data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                "client_id": CLIENT_ID, "code_verifier": verifier,
            })
            for key in ("id_token", "access_token", "refresh_token"):
                if not str(tokens.get(key) or "").strip():
                    raise CodexOAuthError(f"OpenAI login response is missing {key}.")
            profile = _token_profile(str(tokens["id_token"]))
            if not profile["account_id"]:
                raise CodexOAuthError("OpenAI login token is missing the ChatGPT account id.")
            save_codex_login({
                "auth_mode": "chatgpt", "OPENAI_API_KEY": None,
                "tokens": {"id_token": str(tokens["id_token"]), "access_token": str(tokens["access_token"]), "refresh_token": str(tokens["refresh_token"]), "account_id": profile["account_id"]},
                "last_refresh": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }, activate=True)
            self._send_page(handler, 200, "OpenAI authorization completed. You can close this window.")
        except (CodexOAuthError, AuthStoreError) as exc:
            self._send_page(handler, 400, f"OpenAI authorization failed: {exc}")
        finally:
            with self._lock:
                session = self._session
                self._session = None
            if session:
                threading.Thread(target=session["server"].shutdown, daemon=True).start()

    @staticmethod
    def _send_page(handler: BaseHTTPRequestHandler, status: int, message: str) -> None:
        escaped = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        body = f"<!doctype html><meta charset='utf-8'><title>AgentPark</title><body><h2>{escaped}</h2></body>".encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


login_manager = CodexOAuthLoginManager()
