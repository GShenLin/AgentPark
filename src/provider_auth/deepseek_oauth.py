"""Official DeepSeek Harness browser PKCE OAuth login, profile, and wallet balance queries."""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import platform
import secrets
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from src.file_transaction import atomic_write_text
from src.providers.curl_transport import CurlHttpError, CurlHttpTransport, CurlTransportError
from .store import get_account, provider_auth_dir, save_account

PLATFORM_ORIGIN = "https://platform.deepseek.com"
INFERENCE_ORIGIN = "https://api.deepseek.com"
CALLBACK_PATH = "/oauth/callback"
CALLBACK_PORT_CANDIDATES = (56129, 56130, 56131, 0)
CLIENT_VERSION = "0.2.2"
DEFAULT_ATTEMPT_TIMEOUT_SECONDS = 600


class DeepSeekOAuthError(RuntimeError):
    """Raised when DeepSeek OAuth authorization or profile queries fail."""


def _device_id() -> str:
    path = os.path.join(provider_auth_dir("deepseek"), "device-id")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            existing = handle.read().strip()
            if existing:
                return existing
    except FileNotFoundError:
        pass
    value = str(uuid.uuid4())
    atomic_write_text(path, value + "\n", encoding="utf-8")
    return value


def _timezone_offset_seconds() -> int:
    is_dst = time.daylight and time.localtime().tm_isdst > 0
    return -(time.altzone if is_dst else time.timezone)


def _client_headers(locale: str = "zh_CN") -> dict[str, str]:
    return {
        "Accept": "application/json",
        "User-Agent": "AgentPark/1.0",
        "x-client-bundle-id": "",
        "x-client-platform": "web",
        "x-client-version": CLIENT_VERSION,
        "x-client-locale": locale,
        "x-client-timezone-offset": str(_timezone_offset_seconds()),
    }


def _platform_request(
    path: str,
    *,
    method: str = "POST",
    body: dict[str, Any] | None = None,
    token: str | None = None,
    origin: str = PLATFORM_ORIGIN,
    timeout: float = 30.0,
) -> Any:
    headers = _client_headers()
    if token:
        headers["x-dsh-auth-token"] = token
    encoded: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    url = f"{origin.rstrip('/')}{path}"
    try:
        response = CurlHttpTransport().request(
            url=url,
            method=method,
            headers=headers,
            body=encoded,
            timeout_sec=timeout,
            follow_redirects=False,
        )
        if response.status_code == 401 and token:
            raise DeepSeekOAuthError("DeepSeek 账号登录凭据已失效，请重新登录。")
        response.raise_for_status()
        payload = json.loads(response.content.decode("utf-8"))
    except DeepSeekOAuthError:
        raise
    except CurlHttpError as exc:
        detail = exc.content.decode("utf-8", errors="replace")[:500]
        raise DeepSeekOAuthError(f"DeepSeek 授权服务返回 HTTP {exc.status_code}: {detail}") from exc
    except (CurlTransportError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise DeepSeekOAuthError(f"DeepSeek 授权请求失败: {exc}") from exc

    if not isinstance(payload, dict):
        raise DeepSeekOAuthError("DeepSeek 授权服务返回了无效响应。")
    if payload.get("code") == 40003 and token:
        raise DeepSeekOAuthError("DeepSeek 账号登录凭据已过期，请重新登录。")
    if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        msg = str(payload.get("msg") or payload.get("message") or f"code={payload.get('code')}")
        raise DeepSeekOAuthError(f"DeepSeek 授权响应异常: {msg}")
    data = payload["data"]
    if data.get("biz_code") != 0:
        msg = str(data.get("biz_msg") or f"biz_code={data.get('biz_code')}")
        raise DeepSeekOAuthError(f"DeepSeek 授权业务错误: {msg}")
    return data.get("biz_data")


def _validate_browser_url(raw: object, expected_path: str, origin: str = PLATFORM_ORIGIN) -> str:
    parsed = urllib.parse.urlparse(str(raw or ""))
    expected = urllib.parse.urlparse(origin)
    if (
        parsed.scheme != expected.scheme
        or parsed.netloc != expected.netloc
        or parsed.path != expected_path
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise DeepSeekOAuthError("DeepSeek 返回了不受信任的授权跳转地址。")
    return str(raw)


def _extract_profile(user: Any) -> dict[str, str]:
    if not isinstance(user, dict):
        return {"id": "", "name": "", "contact": "", "email": ""}
    uid = str(user.get("id") or "").strip()
    email = str(user.get("email") or "").strip().lower()
    mobile = str(user.get("mobile") or user.get("mobile_number") or "").strip()
    id_profile = user.get("id_profile") if isinstance(user.get("id_profile"), dict) else {}
    name = str(id_profile.get("name") or "").strip()
    contact = mobile or email
    return {"id": uid, "name": name, "contact": contact, "email": email}


def fetch_profile(token: str, *, origin: str = PLATFORM_ORIGIN, timeout: float = 15.0) -> dict[str, str]:
    biz_data = _platform_request("/auth-api/v0/users/current", method="GET", token=token, origin=origin, timeout=timeout)
    return _extract_profile(biz_data)


def fetch_balance(token: str, *, origin: str = PLATFORM_ORIGIN, timeout: float = 15.0) -> dict[str, Any]:
    biz_data = _platform_request(
        "/api/v0/users/get_user_summary", method="GET", token=token, origin=origin, timeout=timeout
    )
    if not isinstance(biz_data, dict):
        raise DeepSeekOAuthError("DeepSeek 余额响应格式异常。")
    return {
        "normalWallets": [
            {"currency": str(item.get("currency") or ""), "balance": str(item.get("balance") or "0")}
            for item in (biz_data.get("normal_wallets") or [])
            if isinstance(item, dict)
        ],
        "bonusWallets": [
            {"currency": str(item.get("currency") or ""), "balance": str(item.get("balance") or "0")}
            for item in (biz_data.get("bonus_wallets") or [])
            if isinstance(item, dict)
        ],
    }


def read_account_credential(*, account_id: str | None = None) -> dict[str, Any]:
    account = get_account("deepseek", account_id)
    if account is None or account.kind != "oauth":
        raise DeepSeekOAuthError("请先在「账号管理 -> DeepSeek」中登录 DeepSeek 账号。")
    token = str(account.credential.get("accessToken") or "").strip()
    if not token:
        raise DeepSeekOAuthError("已保存的 DeepSeek 账号缺少访问令牌，请重新登录。")
    return dict(account.credential)


def _build_credential(token: str, *, issuer: str = PLATFORM_ORIGIN, user: Any = None) -> tuple[dict[str, Any], str, str]:
    profile = _extract_profile(user)
    if not profile["id"] and not profile["contact"]:
        try:
            profile = fetch_profile(token, origin=issuer, timeout=10.0)
        except DeepSeekOAuthError:
            pass
    identity = profile["id"] or profile["contact"] or f"deepseek-{hashlib.sha256(token.encode('utf-8')).hexdigest()[:8]}"
    alias = profile["name"] or profile["contact"] or profile["email"] or identity
    credential = {
        "accessToken": token,
        "issuer": issuer,
        "identity": identity,
        "email": profile["email"],
        "name": profile["name"],
        "contact": profile["contact"],
    }
    return credential, identity, alias


class _LoopbackCallbackServer(ThreadingHTTPServer):
    allow_reuse_address = False


def _stop_server(server: ThreadingHTTPServer) -> None:
    try:
        server.shutdown()
    finally:
        server.server_close()


def _bind_callback_server() -> tuple[ThreadingHTTPServer, int]:
    last_exc: OSError | None = None
    for port in CALLBACK_PORT_CANDIDATES:
        try:
            server = _LoopbackCallbackServer(("127.0.0.1", port), BaseHTTPRequestHandler)
            return server, int(server.server_address[1])
        except OSError as exc:
            last_exc = exc
    raise DeepSeekOAuthError(f"无法启动 DeepSeek 本地 OAuth 回调服务: {last_exc}") from last_exc


class DeepSeekLoginManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: dict[str, Any] | None = None

    def _cleanup_session(self, session: dict[str, Any] | None) -> None:
        if not session:
            return
        timer = session.get("timer")
        if timer is not None:
            timer.cancel()
        server = session.get("server")
        if server is not None:
            threading.Thread(target=_stop_server, args=(server,), daemon=True).start()

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._session and self._session["thread"].is_alive():
                return {
                    "started": False,
                    "authUrl": self._session["auth_url"],
                    "port": self._session["port"],
                }

            verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
            state = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
            server, port = _bind_callback_server()
            redirect_uri = f"http://127.0.0.1:{port}{CALLBACK_PATH}"

            try:
                init_data = _platform_request(
                    "/auth-api/v0/dsh/auth_init",
                    method="POST",
                    body={
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "state": state,
                        "redirect_uri": redirect_uri,
                        "locale": "zh_CN",
                        "login_source": "web",
                    },
                )
                if not isinstance(init_data, dict):
                    raise DeepSeekOAuthError("DeepSeek auth_init 返回了无效载荷。")
                auth_url = _validate_browser_url(init_data.get("authorize_url"), "/dsh/authorize")
                expires_in = min(
                    DEFAULT_ATTEMPT_TIMEOUT_SECONDS,
                    max(60, int(init_data.get("expires_in") or DEFAULT_ATTEMPT_TIMEOUT_SECONDS)),
                )
            except Exception:
                server.server_close()
                raise

            manager = self

            class CallbackHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    manager._handle_callback(self)

                def log_message(self, _format, *_args):
                    return

            server.RequestHandlerClass = CallbackHandler
            thread = threading.Thread(target=server.serve_forever, name="deepseek-oauth-callback", daemon=True)
            session: dict[str, Any] = {
                "auth_url": auth_url,
                "port": port,
                "verifier": verifier,
                "state": state,
                "redirect_uri": redirect_uri,
                "server": server,
                "thread": thread,
                "handled": False,
            }

            def expire() -> None:
                with self._lock:
                    if self._session is session:
                        self._session = None
                        self._cleanup_session(session)

            timer = threading.Timer(expires_in, expire)
            timer.daemon = True
            session["timer"] = timer
            self._session = session
            thread.start()
            timer.start()
            return {"started": True, "authUrl": auth_url, "port": port}

    def _handle_callback(self, handler: BaseHTTPRequestHandler) -> None:
        parsed = urllib.parse.urlparse(handler.path)
        if parsed.path != CALLBACK_PATH:
            handler.send_response(404)
            handler.end_headers()
            return

        with self._lock:
            session = self._session
            if not session or session.get("handled"):
                handler.send_response(410)
                handler.end_headers()
                return
            query = urllib.parse.parse_qs(parsed.query)
            code_values = query.get("code") or []
            state_values = query.get("state") or []
            code = str(code_values[0] if len(code_values) == 1 else "")
            received_state = str(state_values[0] if len(state_values) == 1 else "")
            if not code or not received_state or not secrets.compare_digest(received_state, session["state"]):
                self._send_html(handler, 400, "DeepSeek 授权回调校验失败（state 或 code 无效）。")
                return
            session["handled"] = True
            self._session = None

        try:
            exchange_data = _platform_request(
                "/auth-api/v0/dsh/auth_exchange",
                method="POST",
                body={
                    "code": code,
                    "code_verifier": session["verifier"],
                    "redirect_uri": session["redirect_uri"],
                    "device_id": _device_id(),
                    "device_model": f"{platform.system().lower()}-{platform.machine().lower()}",
                    "os_version": f"{platform.system()} {platform.release()}".strip(),
                },
            )
            if not isinstance(exchange_data, dict):
                raise DeepSeekOAuthError("DeepSeek auth_exchange 返回了无效载荷。")
            token = str(exchange_data.get("token") or "").strip()
            if not token:
                raise DeepSeekOAuthError("DeepSeek 授权交换未返回 token。")
            credential, identity, alias = _build_credential(token, user=exchange_data.get("user"))
            save_account("deepseek", kind="oauth", credential=credential, identity=identity, alias=alias)

            authorized_raw = exchange_data.get("authorized_url")
            completion_url = ""
            if authorized_raw:
                try:
                    validated = _validate_browser_url(authorized_raw, "/dsh/authorized")
                    sep = "&" if "?" in validated else "?"
                    completion_url = f"{validated}{sep}login_source=web"
                except DeepSeekOAuthError:
                    completion_url = ""
            if completion_url:
                handler.send_response(302)
                handler.send_header("Location", completion_url)
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
            else:
                self._send_html(handler, 200, "DeepSeek 授权登录已完成，你可以关闭此窗口。")
        except DeepSeekOAuthError as exc:
            self._send_html(handler, 400, f"DeepSeek 授权失败：{exc}")
        finally:
            self._cleanup_session(session)

    @staticmethod
    def _send_html(handler: BaseHTTPRequestHandler, status: int, message: str) -> None:
        body = f"<!doctype html><meta charset='utf-8'><h2>{html.escape(message)}</h2>".encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)


login_manager = DeepSeekLoginManager()


__all__ = [
    "DeepSeekOAuthError",
    "INFERENCE_ORIGIN",
    "PLATFORM_ORIGIN",
    "fetch_balance",
    "fetch_profile",
    "login_manager",
    "read_account_credential",
]
