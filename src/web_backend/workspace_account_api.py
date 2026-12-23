from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Annotated

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from src.workspace_accounts import AccountExistsError, INITIAL_DEVICE_PASSWORD, SESSION_SECONDS, WorkspaceDeviceAccount, workspace_accounts
from src.peer_network.lan_pairing import PATH as LAN_INVITATION_PATH
from src.peer_network.lan_contracts import LAN_IDENTITY_PATH, LAN_OFFER_PATH
from src.peer_network.principal import PeerPrincipal

from .android_download import ANDROID_DOWNLOAD_PATH
from .request_access import has_owner_access, is_cloud_board_administrator, is_direct_desktop_request


COOKIE = "agentpark_workspace_account"
SESSION_PATH = "/api/access/session"
PHONE_SIGN_IN_PATH = "/api/peers/phone-sign-in"
ACCOUNTS_PATH = "/api/access/accounts"
DEVICE_ACCOUNT_PATH = "/api/access/device-account"
LOGIN_PATHS = {SESSION_PATH, "/api/access/status"}
PUBLIC_STANDARD_GET = re.compile(
    r"/api/(?:workspace/bootstrap|access/status|app/events/stream|device-chat/profile|tools|providers|nodes|"
    r"files/(?:preview|raw|read)|"
    r"graphs(?:/startup/config|/[^/]+(?:/groups|/runner/status)?)?|user-interactions(?:/[^/]+)?|"
    r"mobile/(?:device-directory|pcs(?:/[^/]+/graphs(?:/[^/]+/(?:entry|nodes(?:/[^/]+/conversation)?))?)?)|"
    r"nodes/instances/(?:configs|[^/]+/(?:live|memory|config|message-queue|sessions(?:/(?:default|[0-9a-f]{32})/history)?)))"
)
STANDARD_POST = re.compile(
    r"/api/(?:mobile/pcs/[^/]+/graphs/[^/]+/nodes/[^/]+/messages|"
    r"graphs/[^/]+/runner/start|user-interactions/[^/]+/submit|"
    r"nodes/instances/[^/]+/(?:pending|control|memory/(?:turns|messages)/delete|sessions/(?:default|[0-9a-f]{32})/(?:messages|history/delete)))"
)
WORKER_PROTOCOL_POST = re.compile(
    r"/api/remote-workers/(?:register|[^/]+/(?:poll|heartbeat|cancellations/poll|tasks/[^/]+/result))"
)
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00]+$")]
Password = Annotated[str, StringConstraints(min_length=8, max_length=256)]


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: Username
    password: Password


class CreateAccount(Login):
    developer: bool = False


class UpdateAccount(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: Username
    developer: bool
    password: Password | None = None


class DevicePassword(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    password: Password


def is_standard_workspace_request(method: str, path: str) -> bool:
    return bool(method == "GET" and (PUBLIC_STANDARD_GET.fullmatch(path) or path.startswith("/memories/"))
                or method == "POST" and STANDARD_POST.fullmatch(path))


def _same_origin(request: Request) -> None:
    if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "A same-origin account request is required.")


def _require_account_manager(request: Request) -> None:
    if not has_owner_access(request):
        raise HTTPException(403, "Administrator permission is required.")
    if request.url.scheme != "https" and not is_direct_desktop_request(request) and not is_cloud_board_administrator(request):
        raise HTTPException(403, "Account management requires HTTPS or a local desktop connection.")


class WorkspaceAccountMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        token = request.cookies.get(COOKIE, "")
        if not path.startswith(("/api/", "/memories/")) or request.method == "OPTIONS":
            await self.app(scope, receive, send)
            return
        if request.method == "POST" and path in {LAN_IDENTITY_PATH, LAN_OFFER_PATH, LAN_INVITATION_PATH}:
            await self.app(scope, receive, send)
            return
        if not token:
            worker_protocol = (
                request.method == "GET" and path == "/api/remote-workers/service"
                or request.method == "POST" and WORKER_PROTOCOL_POST.fullmatch(path)
            )
            trusted = is_direct_desktop_request(request) or isinstance(
                getattr(request.state, "peer_principal", None), PeerPrincipal
            )
            if trusted or worker_protocol or not await run_in_threadpool(workspace_accounts.enabled):
                await self.app(scope, receive, send)
                return
        account = await run_in_threadpool(workspace_accounts.authenticate, token, local=is_direct_desktop_request(request)) if token else None
        request.state.workspace_account = account
        request.state.workspace_account_selected = True
        detail = ""
        code = 403
        if path not in LOGIN_PATHS:
            if not account:
                code, detail = 401, "Account session expired. Please sign in."
            elif not account.developer and not (
                is_standard_workspace_request(request.method, path)
                or request.method == "POST" and path == PHONE_SIGN_IN_PATH and is_direct_desktop_request(request)
                or request.method == "GET" and path == ANDROID_DOWNLOAD_PATH and is_direct_desktop_request(request)
            ):
                detail = "Administrator permission is required."
        if detail:
            await JSONResponse({"detail": detail}, status_code=code)(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def register_workspace_accounts(
    app: FastAPI, *, device_registration: Callable[[], tuple[str | None, str]] | None = None,
) -> None:
    attempts: dict[str, deque[float]] = {}
    attempts_lock = threading.Lock()

    @app.exception_handler(RequestValidationError)
    async def protect_password_errors(request: Request, exc: RequestValidationError):
        if request.url.path in {ACCOUNTS_PATH, DEVICE_ACCOUNT_PATH, SESSION_PATH}:
            return JSONResponse({"detail": "Enter a valid username of up to 100 characters and a password of 8–256 characters."},
                                status_code=422)
        return await request_validation_exception_handler(request, exc)

    def current_account(account: WorkspaceDeviceAccount) -> dict:
        account_id, enrollment_state = device_registration() if device_registration else (None, None)
        return {"username": account.username, "id": account_id, "enrollment_state": enrollment_state,
                "initial_password": INITIAL_DEVICE_PASSWORD if account.uses_initial_password else None}

    @app.get(ACCOUNTS_PATH)
    def list_accounts(request: Request, response: Response):
        _require_account_manager(request)
        response.headers["Cache-Control"] = "no-store"
        device = workspace_accounts.device_account()
        return {"accounts": workspace_accounts.list_accounts(), "current_account": current_account(device) if device else None}

    @app.put(DEVICE_ACCOUNT_PATH)
    def update_device_account(payload: DevicePassword, request: Request, response: Response):
        _require_account_manager(request)
        if request.headers.get("origin") is not None:
            _same_origin(request)
        device = workspace_accounts.update_device_password(payload.password)
        if device is None:
            raise HTTPException(404, "Device account not found.")
        response.headers["Cache-Control"] = "no-store"
        return current_account(device)

    @app.post(ACCOUNTS_PATH, status_code=201)
    def create_account(payload: CreateAccount, request: Request):
        _require_account_manager(request)
        if request.headers.get("origin") is not None:
            _same_origin(request)
        try:
            return workspace_accounts.create(payload.username, payload.password, payload.developer)
        except AccountExistsError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.put(ACCOUNTS_PATH)
    def update_account(payload: UpdateAccount, request: Request):
        _require_account_manager(request)
        if request.headers.get("origin") is not None:
            _same_origin(request)
        account = workspace_accounts.update(payload.username, payload.developer, payload.password)
        if account is None:
            raise HTTPException(404, "Account not found.")
        return account

    @app.post(SESSION_PATH)
    def login(payload: Login, request: Request):
        _same_origin(request)
        if request.url.scheme != "https" and not is_direct_desktop_request(request):
            raise HTTPException(403, "Account sign-in requires HTTPS or a local desktop connection.")
        now = time.monotonic()
        address = request.client.host if request.client else ""
        with attempts_lock:
            for key in tuple(attempts):
                if now - attempts[key][-1] >= 60:
                    del attempts[key]
            if address not in attempts and len(attempts) >= 1000:
                raise HTTPException(429, "Too many login attempts. Try again in a minute.")
            recent = attempts.setdefault(address, deque())
            while recent and now - recent[0] >= 60:
                recent.popleft()
            if len(recent) >= 5:
                raise HTTPException(429, "Too many login attempts. Try again in a minute.")
            recent.append(now)
        token = workspace_accounts.login(payload.username, payload.password, request.cookies.get(COOKIE, ""),
                                          local=is_direct_desktop_request(request))
        if token is None:
            raise HTTPException(401, "Incorrect username or password.")
        response = JSONResponse({"ok": True})
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                            secure=request.url.scheme == "https", samesite="strict", path="/")
        return response

    @app.delete(SESSION_PATH)
    def logout(request: Request):
        _same_origin(request)
        workspace_accounts.logout(request.cookies.get(COOKIE, ""))
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")
        return response
