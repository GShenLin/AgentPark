from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .contracts import Signal
from .enrollment import DeviceAdmissions
from .identity import DeviceIdentity, peer_id, verify, verify_signal
from .personal_routes import register_personal_routes
from .portal_auth import COOKIE, PHONE_BINDING_SECONDS, SESSION_SECONDS, PortalAuth, PortalSession
from .portal_sign_in import SIGN_IN_CODE_MAX_LENGTH, SIGN_IN_CODE_PATTERN
from .ice import TurnIssuer
from .portal_ice import PORTAL_SIGNAL, PortalIceOrder


LOGGER = logging.getLogger(__name__)


def register_portal_routes(app, registry, signing_identity: DeviceIdentity, password: str, web_root: Path | None, turn: TurnIssuer, *, username: str, accounts, verification, admissions: DeviceAdmissions):
    auth = PortalAuth(password, username, accounts=accounts)

    async def read_credentials(request: Request, limits: dict[str, int]) -> dict[str, str]:
        auth.require_origin(request)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 4096:
                raise HTTPException(413, "Login request is too large.")
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or body.keys() != limits.keys() or not all(
                isinstance(value, str) and 0 < len(value) <= limits[key] and value.encode("utf-8") for key, value in body.items()
            ):
                raise ValueError("Invalid login request.")
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, "Invalid login request.") from exc
        return body

    def set_session_cookie(request: Request, response: Response, token: str, max_age: int) -> None:
        local = request.url.hostname in {"127.0.0.1", "localhost", "::1"}
        response.set_cookie(COOKIE, token, max_age=max_age, httponly=True, secure=not local, samesite="strict", path="/")

    def session_response(request: Request, token: str, *, device_id: str | None = None) -> Response:
        response = JSONResponse({"device_id": device_id}) if device_id else Response(status_code=204)
        set_session_cookie(request, response, token, PHONE_BINDING_SECONDS if device_id else SESSION_SECONDS)
        response.headers["Cache-Control"] = "no-store"
        return response

    register_personal_routes(app, auth, accounts, verification, registry, signing_identity.peer_id,
                             read_credentials, session_response)

    @app.post("/portal/api/login")
    async def login_service(request: Request):
        body = await read_credentials(request, {"password": 4096})
        return session_response(request, auth.login(body["password"], request.client.host))

    @app.post("/portal/api/account-login")
    async def login_account(request: Request):
        body = await read_credentials(request, {"username": 100, "password": 256})
        token = auth.login(body["password"], request.client.host, username=body["username"].strip())
        return session_response(request, token)

    @app.post("/portal/api/workspace-qr-login")
    async def login_code(request: Request):
        body = await read_credentials(request, {"code": SIGN_IN_CODE_MAX_LENGTH})
        if not re.fullmatch(SIGN_IN_CODE_PATTERN, body["code"]):
            raise HTTPException(400, "Invalid sign-in code.")
        token, device_id = auth.redeem(body["code"], signing_identity.peer_id, registry.devices)
        return session_response(request, token, device_id=device_id)

    def directory_permissions(session: PortalSession) -> dict[str, bool]:
        if session.user_id:
            return accounts.device_permissions(session.user_id)
        return {session.device_id: False} if session.device_id else {}

    @app.get("/portal/api/admin/devices")
    async def admin_devices(request: Request, response: Response):
        if not auth.require_session(request).administrator:
            raise HTTPException(403, "Device center administrator required.")
        response.headers["Cache-Control"] = "no-store"
        return {"devices": registry.snapshot()}

    @app.get("/portal/api/enrollments")
    async def enrollments(request: Request, response: Response):
        permissions = directory_permissions(auth.require_session(request))
        response.headers["Cache-Control"] = "no-store"
        return {"devices": admissions.directory(permissions)}

    @app.get("/portal/api/devices")
    async def devices(request: Request, response: Response):
        session = auth.require_session(request)
        response.headers["Cache-Control"] = "no-store"
        principal = ("device", session.device_id) if session.device_id else ("account", auth.username)
        if session.workspace_grant:
            token = request.cookies[COOKIE]
            auth.renew_phone_binding(token)
            set_session_cookie(request, response, token, PHONE_BINDING_SECONDS)
            principal = ("workspace", session.device_id, session.workspace_grant)
        if session.user_id:
            principal = ("personal", session.user_id)
        permissions = directory_permissions(session)
        scope = hashlib.sha256(json.dumps([signing_identity.peer_id, *principal]).encode("utf-8")).hexdigest()
        response.headers["X-AgentPark-History-Scope"] = scope
        response.headers["X-AgentPark-History-Expires"] = str(session.expires_at)
        return {
            "devices": [device for device in registry.snapshot() if device["peer_id"] in permissions],
            "enrollments": admissions.directory(permissions),
            "bound_device_id": session.device_id,
            "administrator": session.administrator,
            **({"personal_account": accounts.label(session.user_id),
                "password_account": accounts.identity(session.user_id)[0] == "password"} if session.user_id else {}),
        }

    @app.post("/portal/api/logout")
    async def logout(request: Request):
        auth.require_origin(request)
        session = auth.logout(request.cookies.get(COOKIE, ""))
        if session:
            for browser in list(session.browser_ids):
                socket = registry.browsers.get(browser)
                if socket:
                    await socket.close(code=1000)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path="/")
        return response

    @app.websocket("/portal/connect")
    async def connect(socket: WebSocket):
        try:
            auth.require_origin(socket)
            session = auth.require_session(socket)
            if len(session.browser_ids) >= 8:
                raise HTTPException(429, "Too many open Boards.")
        except HTTPException:
            await socket.close(code=1008)
            return
        await socket.accept()
        browser = None
        try:
            challenge = secrets.token_hex(32)
            await socket.send_json({"kind": "challenge", "challenge": challenge})
            raw = await asyncio.wait_for(socket.receive_text(), 10)
            if len(raw) > 2048:
                raise ValueError("Invalid browser proof size.")
            proof = json.loads(raw)
            if set(proof) != {"public_key", "signature"}:
                raise ValueError("Invalid browser proof.")
            verify(proof["public_key"], proof["signature"], {"challenge": challenge})
            browser = peer_id(proof["public_key"])
            if browser in registry.browsers or browser in registry.devices:
                raise ValueError("Browser identity is already connected.")
            if auth.sessions.get(socket.cookies.get(COOKIE)) is not session or session.expires_at <= time.time():
                raise ValueError("Session ended.")
            if len(session.browser_ids) >= 8:
                raise ValueError("Too many open Boards.")
            registry.browsers[browser] = socket
            registry.browser_locks[browser] = asyncio.Lock()
            session.browser_ids.add(browser)
            connection_expires_at = session.expires_at
            await registry.send_browser(browser, {"kind": "ready", "peer_id": browser, "board_protocol": "trickle-ice-v1",
                                                 "ice": turn.issue(browser, expires_at=connection_expires_at,
                                                                   lifetime_seconds=SESSION_SECONDS).model_dump()})
            count = 0
            ice_order = PortalIceOrder()
            while True:
                remaining = connection_expires_at - time.time()
                if remaining <= 0:
                    break
                raw = await asyncio.wait_for(socket.receive_text(), remaining)
                if auth.sessions.get(socket.cookies.get(COOKIE)) is not session:
                    break
                count += 1
                if len(raw.encode()) > 70000 or count > 130:
                    raise ValueError("Browser signaling limit exceeded.")
                signal = PORTAL_SIGNAL.validate_json(raw)
                if verify_signal(signal, signal.target) != browser:
                    raise ValueError("Browser must send its own signed signal.")
                permissions = accounts.device_permissions(session.user_id) if session.user_id else {}
                if not (session.administrator or session.device_id == signal.target or signal.target in permissions):
                    await registry.send_browser(browser, {"kind": "error", "error": "This sign-in does not grant access to the requested computer."})
                    continue
                ice_order.accept(signal)
                target = registry.devices.get(signal.target)
                if target is None or not target.portal_board:
                    await registry.send_browser(browser, {"kind": "error", "error": "Device is offline or cloud Board access is disabled."})
                    continue
                previous = registry.browser_targets.get(browser)
                if previous and previous != signal.target:
                    raise ValueError("Open a separate Board session for another device.")
                registry.browser_targets[browser] = signal.target
                registry.browser_sessions[browser] = signal.session_id
                ticket = {"browser_id": browser, "target": signal.target, "session_id": signal.session_id,
                          "expires_at": connection_expires_at}
                if session.user_id:
                    ticket["personal_account"] = session.user_id
                    if permissions[signal.target]:
                        ticket["read_only"] = True
                if session.workspace_grant:
                    ticket["workspace_grant"] = session.workspace_grant
                ticket["signature"] = signing_identity.sign(ticket)
                await registry.send_device(signal.target, {"kind": "portal_signal", "signal": signal.model_dump(), "ticket": ticket})
            await socket.close(code=1000)
        except WebSocketDisconnect:
            pass
        except (ValueError, TypeError, KeyError, InvalidSignature, ValidationError, TimeoutError, ConnectionError) as exc:
            LOGGER.warning("Portal signaling ended: %s", exc)
            await socket.close(code=1008)
        finally:
            if browser and registry.browsers.get(browser) is socket:
                target = registry.browser_targets.pop(browser, None)
                registry.browser_sessions.pop(browser, None)
                registry.browsers.pop(browser)
                registry.browser_locks.pop(browser)
                session.browser_ids.discard(browser)
                if target in registry.devices:
                    try:
                        await registry.send_device(target, {"kind": "portal_close", "peer_id": browser})
                    except (ConnectionError, RuntimeError):
                        LOGGER.warning("Device disconnected before portal closure could be delivered.")

    if web_root is not None:
        web_root = web_root.resolve()
        if (web_root / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=web_root / "assets"), name="portal-assets")

        @app.get("/portal-sw.js")
        async def worker():
            path = web_root / "portal-sw.js"
            if not path.is_file():
                raise HTTPException(503, "Build and deploy the AgentPark frontend first.")
            return FileResponse(path, media_type="application/javascript", headers={"Cache-Control": "no-store", "Service-Worker-Allowed": "/"})

        index_cache: dict[str, tuple[tuple[int, int], str]] = {}

        async def index():
            path = web_root / "index.html"
            try:
                stat = path.stat()
            except OSError as exc:
                raise HTTPException(503, "Build and deploy the AgentPark frontend first.") from exc
            if not path.is_file():
                raise HTTPException(503, "Build and deploy the AgentPark frontend first.")
            stamp = (stat.st_mtime_ns, stat.st_size)
            cached = index_cache.get("html")
            if cached is not None and cached[0] == stamp:
                html = cached[1]
            else:
                raw_html = await asyncio.to_thread(path.read_text, encoding="utf-8")
                html = raw_html.replace("<head>", '<head><meta name="agentpark-portal" content="1">', 1)
                index_cache["html"] = (stamp, html)
            return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff"})

        app.get("/")(index)

        @app.get("/board/{device_id}")
        async def board(device_id: str):
            if not re.fullmatch(r"[a-f0-9]{64}", device_id):
                raise HTTPException(404, "Device not found.")
            return await index()

    return auth
