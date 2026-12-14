"""Purpose-bound verification for registering, signing in and managing an account."""
import re

from fastapi import HTTPException, Request

from .account_verification import Channel, Contact, VerificationProvider


class ContactVerification:
    def __init__(self, accounts, providers: dict[Channel, VerificationProvider | None], limits: dict[Channel, int]):
        self.accounts, self.providers, self.limits = accounts, providers, limits

    def provider(self, channel: Channel) -> VerificationProvider:
        provider = self.providers[channel]
        if provider is None:
            raise HTTPException(503, f"{channel.upper()} verification is not configured on this device center.")
        return provider

    async def send(self, contact, purpose, request):
        provider = self.provider(contact.channel)
        key = self.accounts.reserve(contact, purpose, request.client.host, self.limits[contact.channel])
        await provider.send(contact.value, key)
        self.accounts.sent(key)

    async def verified(self, contact, purpose, code):
        provider = self.provider(contact.channel)
        if not re.fullmatch(r"[0-9]{6}", code):
            raise HTTPException(400, "Enter the six-digit verification code.")
        key = self.accounts.verification(contact, purpose)
        if not await provider.verify(contact.value, code, key):
            raise HTTPException(401, "Invalid or expired verification code.")
        return key


def register_verification_routes(app, accounts, auth, verification, read, session_response):
    async def credentials(channel, request, *, code=False):
        field, limit = ("phone", 11) if channel == "sms" else ("email", 254)
        fields = {field: limit}
        if code:
            fields["code"] = 6
        body = await read(request, fields)
        return Contact.parse(channel, body[field]), body.get("code")

    @app.post("/portal/api/{channel}/register-code", status_code=204)
    async def registration_code(channel: Channel, request: Request):
        contact, _ = await credentials(channel, request)
        await verification.send(contact, "register", request)

    @app.post("/portal/api/{channel}/send", status_code=204)
    async def login_code(channel: Channel, request: Request):
        contact, _ = await credentials(channel, request)
        await verification.send(contact, "login", request)

    async def finish(channel, request, *, register):
        contact, code = await credentials(channel, request, code=True)
        key = await verification.verified(contact, "register" if register else "login", code)
        user = accounts.authenticate(key, contact, register=register)
        return session_response(request, auth.personal_session(user))

    @app.post("/portal/api/{channel}/register")
    async def register(channel: Channel, request: Request):
        return await finish(channel, request, register=True)

    @app.post("/portal/api/{channel}/login")
    async def login(channel: Channel, request: Request):
        return await finish(channel, request, register=False)
