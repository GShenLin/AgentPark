from __future__ import annotations

import secrets
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException, Request

from .coordinator_registry import DeviceConnection
from .personal_accounts import PersonalAccounts
from .portal_sign_in import PORTAL_SESSION_SECONDS, SignInCode


COOKIE = "agentpark_portal_session"
SESSION_SECONDS = PORTAL_SESSION_SECONDS
PHONE_BINDING_SECONDS = 365 * 24 * 60 * 60


@dataclass
class PortalSession:
    expires_at: int
    browser_ids: set[str]
    device_id: str | None = None

    user_id: str | None = None
    workspace_grant: str | None = None

    @property
    def administrator(self) -> bool:
        return self.device_id is None and self.user_id is None


class PortalAuth:
    def __init__(self, password: str, username: str = "admin", *, accounts: PersonalAccounts):
        if password and len(password) < 8:
            raise ValueError("Portal password must contain at least 8 characters.")
        if not username or username != username.strip() or len(username) > 100:
            raise ValueError("Invalid portal account username.")
        self.password = password
        self.username = username
        self.accounts = accounts
        self.sessions: dict[str, PortalSession] = {}
        self.attempts: dict[str, deque[float]] = {}

    @staticmethod
    def require_origin(request) -> None:
        origin = request.headers.get("origin")
        if not origin or urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "Same-origin portal request required.")

    @staticmethod
    def limit_attempts(attempts_by_address, address):
        now = time.time()
        for key in [k for k, values in attempts_by_address.items() if not values or now - values[-1] >= 60]:
            del attempts_by_address[key]
        if address not in attempts_by_address and len(attempts_by_address) >= 1000:
            raise HTTPException(429, "Login rate limit exceeded.")
        attempts = attempts_by_address.setdefault(address, deque())
        while attempts and now - attempts[0] > 60:
            attempts.popleft()
        if len(attempts) >= 5:
            raise HTTPException(429, "Too many login attempts. Try again in a minute.")
        attempts.append(now)

    def login(self, password: str, address: str, *, username: str | None = None) -> str:
        if not self.password:
            raise HTTPException(503, "Portal login is not configured on the coordinator.")
        self.limit_attempts(self.attempts, address)
        username_matches = username is None or secrets.compare_digest(username.encode(), self.username.encode())
        password_matches = secrets.compare_digest(password.encode(), self.password.encode())
        if not (username_matches and password_matches):
            raise HTTPException(401, "Incorrect portal credentials.")
        return self._new_session(time.time())

    def redeem(self, encoded: str, audience: str, devices: Mapping[str, DeviceConnection]) -> tuple[str, str]:
        now = time.time()
        try:
            device_id, code = SignInCode.verify(encoded, audience, now)
        except (ValueError, InvalidSignature) as exc:
            raise HTTPException(401, "Invalid or expired sign-in code.") from exc
        device = devices.get(device_id)
        if not device or not device.portal_board:
            raise HTTPException(409, "The computer is offline or Board access is disabled.")
        token = self._new_session(now, device_id, workspace_grant=code.workspace_grant)
        try:
            self.accounts.bind_phone(token, device_id, code.workspace_grant, code.nonce, code.expires_at,
                                     int(now) + PHONE_BINDING_SECONDS)
        except Exception:
            self.sessions.pop(token, None)
            raise
        return token, device_id

    def personal_session(self, user_id: str) -> str:
        return self._new_session(time.time(), user_id=user_id)

    def _new_session(self, now: float, device_id: str | None = None, *, user_id: str | None = None,
                     workspace_grant: str | None = None, token: str | None = None,
                     binding_expires: int | None = None) -> str:
        self.sessions = {key: value for key, value in self.sessions.items() if value.expires_at > now}
        if len(self.sessions) >= 100:
            raise HTTPException(429, "Too many active portal sessions.")
        token = token or secrets.token_urlsafe(32)
        expires_at = int(now) + SESSION_SECONDS
        if binding_expires is not None:
            expires_at = min(expires_at, binding_expires)
        self.sessions[token] = PortalSession(expires_at, set(), device_id, user_id, workspace_grant)
        return token

    def require_session(self, request) -> PortalSession:
        token = request.cookies.get(COOKIE, "")
        now = time.time()
        session = self.sessions.get(token)
        if session is not None and session.expires_at > now:
            return session
        binding = self.accounts.phone_binding(token, now)
        if binding is None:
            raise HTTPException(401, "Portal session expired. Please sign in.")
        device, grant, expires = binding
        self._new_session(now, device, workspace_grant=grant, token=token, binding_expires=expires)
        return self.sessions[token]

    def logout(self, token: str) -> PortalSession | None:
        self.accounts.unbind_phone(token)
        return self.sessions.pop(token, None)

    def renew_phone_binding(self, token: str) -> None:
        now = int(time.time())
        self.accounts.extend_phone_binding(token, now, now + PHONE_BINDING_SECONDS)
