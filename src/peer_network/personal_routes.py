"""Personal portal authentication and device-scoped account grants."""
import secrets
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .account_verification import Contact
from .password_routes import register_password_routes
from .verification_routes import ContactVerification, register_verification_routes
from .portal_sign_in import BindingCode, MemberAccessCommand, MemberCommand


@dataclass
class BrowserLogin:
    private: str
    expires: float
    browser: str
    user: str | None = None


class SignedMembers(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    proof: str = Field(pattern=r"^[A-Za-z0-9_-]{1,768}$")


def register_personal_routes(app, auth, accounts, verification: ContactVerification, registry, audience, read, session_response):
    register_verification_routes(app, accounts, auth, verification, read, session_response)
    verify_password = register_password_routes(app, accounts, auth, read, session_response)
    pending: dict[str, BrowserLogin] = {}

    def personal(request):
        user = auth.require_session(request).user_id
        if user is None:
            raise HTTPException(403, "Sign in with your personal account.")
        return user

    def challenge(key):
        item = pending.get(key)
        if not item or item.expires <= time.time():
            raise HTTPException(410, "This browser login code has expired.")
        return item

    def device_proof(kind, raw):
        try:
            device, proof = kind.verify(raw, audience, time.time())
        except (ValueError, InvalidSignature) as exc:
            raise HTTPException(400, "Invalid or expired device authorization.") from exc
        live = registry.devices.get(device)
        if live is None or (kind is BindingCode and not live.portal_board):
            raise HTTPException(409, "The device is offline or Board access is disabled.")
        return device, proof, live.display_name

    async def close_boards(session, device=None):
        for browser in list(session.browser_ids):
            socket = registry.browsers.get(browser)
            target = registry.browser_targets.get(browser)
            if socket is None or (device is not None and target != device):
                continue
            if target in registry.devices:
                await registry.send_device(target, {"kind": "portal_close", "peer_id": browser})
                registry.browser_targets.pop(browser, None)
            await socket.close(code=1008)

    async def disconnect(user, device):
        for session in list(auth.sessions.values()):
            if session.user_id == user:
                await close_boards(session, device)

    @app.post("/portal/api/profile/{action}")
    async def profile(action: str, request: Request):
        user = personal(request)
        if action not in {"change-phone", "delete"}:
            raise HTTPException(404)
        channel, name = accounts.identity(user)
        if channel == "password":
            if action != "delete":
                raise HTTPException(400, "This account uses password authentication.")
            body = await read(request, {"password": 256})
            if await verify_password(name, body["password"], request.client.host) != user:
                raise HTTPException(409, "The signed-in account changed.")
            accounts.delete_password_user(user)
        else:
            fields = {"code": 6}
            if action == "change-phone":
                fields.update(phone=11, new_code=6)
            body = await read(request, fields)
            old = accounts.contact(user)
            old_key = await verification.verified(old, "profile:" + user, body["code"])
            if action == "change-phone":
                new = Contact.parse("sms", body["phone"])
                new_key = await verification.verified(new, "change:" + user, body["new_code"])
                accounts.change_phone(user, old, old_key, new, new_key)
            else:
                accounts.delete_user(user, old, old_key)
        for key in [k for k, v in pending.items() if v.user == user]:
            del pending[key]
        sessions = [auth.sessions.pop(k) for k in list(auth.sessions) if auth.sessions[k].user_id == user]
        for session in sessions:
            await close_boards(session)
        return Response(status_code=204)

    @app.post("/portal/api/profile-code", status_code=204)
    async def profile_code(request: Request):
        auth.require_origin(request)
        user = personal(request)
        await verification.send(accounts.contact(user), "profile:" + user, request)

    @app.post("/portal/api/change-phone-code", status_code=204)
    async def change_phone_code(request: Request):
        body = await read(request, {"phone": 11})
        user = personal(request)
        await verification.send(Contact.parse("sms", body["phone"]), "change:" + user, request)

    @app.post("/portal/api/browser-login/new")
    async def new(request: Request, response: Response):
        auth.require_origin(request)
        now = time.time()
        for key in [key for key, row in pending.items() if row.expires <= now]:
            del pending[key]
        if len(pending) >= 1000:
            raise HTTPException(429, "Too many pending browser logins.")
        key = secrets.token_urlsafe(32)
        item = BrowserLogin(secrets.token_urlsafe(32), now + 120, request.headers.get("user-agent", "")[:200])
        pending[key] = item
        response.headers["Cache-Control"] = "no-store"
        return {"code": key, "private": item.private, "expires_in": 120}

    @app.post("/portal/api/browser-login/check")
    async def check(request: Request):
        body = await read(request, {"code": 43, "private": 43})
        item = challenge(body["code"])
        if not secrets.compare_digest(item.private.encode(), body["private"].encode()):
            raise HTTPException(403, "Browser login does not match.")
        if item.user is None:
            return Response(status_code=202, headers={"Cache-Control": "no-store"})
        token = auth.personal_session(item.user)
        del pending[body["code"]]
        return session_response(request, token)

    @app.post("/portal/api/authorization/{purpose}/{step}")
    async def authorization(purpose: str, step: str, request: Request):
        if step not in {"preview", "confirm"}:
            raise HTTPException(404)
        fields = {"code": 512} if step == "preview" else {"code": 512, "account_id": 32}
        body = await read(request, fields)
        user = personal(request)
        if step == "confirm" and body["account_id"] != user:
            raise HTTPException(409, "The signed-in account changed. Scan the code again.")
        if purpose == "browser":
            item = challenge(body["code"])
            if item.user is not None:
                raise HTTPException(409, "Browser login already confirmed.")
            if step == "confirm":
                item.user = user
            target = item.browser
        elif purpose == "bind":
            device, proof, target = device_proof(BindingCode, body["code"])
            if step == "confirm":
                accounts.bind(user, device, proof.nonce, proof.expires_at)
        else:
            raise HTTPException(404)
        return {"target": target, "account": accounts.label(user), "account_id": user}

    @app.delete("/portal/api/my-devices/{device}", status_code=204)
    async def unbind(device: str, request: Request):
        auth.require_origin(request)
        user = personal(request)
        accounts.remove(user, device)
        await disconnect(user, device)

    @app.post("/portal/api/device-members")
    async def members(command: SignedMembers, response: Response):
        device, proof, _ = device_proof(MemberCommand, command.proof)
        remaining = accounts.manage_members(device, proof.account, proof.nonce, proof.expires_at)
        if proof.account:
            await disconnect(proof.account, device)
        response.headers["Cache-Control"] = "no-store"
        return {"members": remaining}

    @app.post("/portal/api/device-member-access")
    async def member_access(command: SignedMembers, response: Response):
        device, proof, _ = device_proof(MemberAccessCommand, command.proof)
        members = accounts.member_access(device, proof)
        if proof.account:
            await disconnect(proof.account, device)
        response.headers["Cache-Control"] = "no-store"
        return {"members": members}
