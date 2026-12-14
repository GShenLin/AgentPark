"""Android model authorization through the system browser and an app-private loopback listener."""
from __future__ import annotations

import hmac
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.provider_auth import chatgpt_plan
from src.provider_auth.store import get_account
from .request_access import is_local_desktop_request


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    account_id: str | None = Field(None, pattern=r"^[a-f0-9]{12}$")


class _Callback(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # The URL carries a single-use authorization code.
        pass

    def do_GET(self):
        attempt = self.server.attempt
        url = urlsplit(self.path)
        try:
            params = parse_qs(url.query, max_num_fields=24)
        except ValueError:
            self.send_error(400, "Invalid callback")
            return
        state = params.get("state", [""])[0]
        if (url.path != "/auth/callback" or not hmac.compare_digest(attempt.state.encode(), state.encode())
                or self.headers.get("Host") != urlsplit(attempt.redirect).netloc):
            self.send_error(400, "Invalid callback")
            return
        with attempt.lock:
            if attempt.phase != "waiting":
                self.send_error(409, "Sign-in is no longer pending")
                return
            attempt.phase = "exchanging"
        try:
            if "error" in params:
                raise chatgpt_plan.ModelAuthorizationError("服务商未批准此次授权。")
            attempt.complete(params)
            attempt.phase = "ready"
            message = "授权成功。请返回 AgentPark。"
        except Exception as error:
            # Only publish controlled diagnostics, never token responses or callback parameters.
            attempt.error = str(error) if isinstance(error, chatgpt_plan.ModelAuthorizationError) else f"账号授权失败（{type(error).__name__}）。"
            attempt.phase = "failed"
            message = "授权未完成。请返回 AgentPark 查看结果。"
        body = message.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Attempt:
    def __init__(self, payload: LoginRequest):
        self.account = get_account(chatgpt_plan.PROVIDER, payload.account_id) if payload.account_id else None
        if payload.account_id and not self.account:
            raise HTTPException(400, "Unknown ChatGPT registration.")
        self.state, self.nonce, self.verifier = (secrets.token_urlsafe(32) for _ in range(3))
        self.lock = threading.Lock()
        self.phase, self.error, self.selection = "waiting", "", {}
        self.created = time.monotonic()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Callback)
        self.server.attempt = self
        self.redirect = f"http://127.0.0.1:{self.server.server_port}/auth/callback"
        self.server.timeout = 0.5

    def run(self):
        with self.server:
            while time.monotonic() - self.created < 600 and self.phase in {"waiting", "exchanging"}:
                self.server.handle_request()
        with self.lock:
            if self.phase == "waiting":
                self.error, self.phase = "此次授权已超时。", "failed"

    def url(self):
        return chatgpt_plan.auth_url(self.redirect, self.state, self.nonce, self.verifier, self.account)

    def complete(self, params):
        code, = params.get("code", [])
        client = params.get("client_id", [self.account.credential["client_id"] if self.account else ""])[0]
        account, available = chatgpt_plan.finish(code, client, self.redirect, self.verifier, self.nonce, self.account)
        self.selection = {"account_id": account.id, "models": available}


_attempts: dict[str, _Attempt] = {}
_lock = threading.Lock()


def _require_phone(request):
    if os.environ.get("AGENTPARK_ANDROID_APP") != "1" or not is_local_desktop_request(request):
        raise HTTPException(403, "Open model authorization in the phone's local workspace.")


def start_android_model_login(payload: LoginRequest, request: Request):
    _require_phone(request)
    with _lock:
        for key, old in list(_attempts.items()):
            if time.monotonic() - old.created >= 660:
                del _attempts[key]
        attempt = _Attempt(payload)
        try:
            url = attempt.url()
        except Exception:
            attempt.server.server_close()
            raise
        key = secrets.token_urlsafe(24)
        _attempts[key] = attempt
        threading.Thread(target=attempt.run, daemon=True, name="android-model-oauth").start()
        return {"attempt": key, "url": url}


def android_model_login_status(attempt: str, request: Request):
    _require_phone(request)
    with _lock:
        item = _attempts.get(attempt)
    if not item:
        raise HTTPException(404, "授权会话已结束，请重新登录。")
    return {"phase": item.phase, "error": item.error, **item.selection}


def cancel_android_model_login(attempt: str, request: Request):
    _require_phone(request)
    with _lock:
        item = _attempts.get(attempt)
    if item:
        with item.lock:
            if item.phase == "exchanging":
                raise HTTPException(409, "服务商正在确认授权。")
            if item.phase == "waiting":
                item.error, item.phase = "已取消授权。", "failed"
    return {"ok": True}
