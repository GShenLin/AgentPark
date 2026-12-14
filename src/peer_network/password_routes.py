"""Username/password authentication for personal device-center sessions."""
import asyncio
import secrets

from fastapi import HTTPException, Request

from src.password_hash import password_hash


def register_password_routes(app, accounts, auth, read, session_response):
    attempts = {}
    workers = asyncio.Semaphore(2)

    async def derive(password, salt):
        async with workers:
            return await asyncio.to_thread(password_hash, password, salt)

    async def verify(name, password, address):
        auth.limit_attempts(attempts, address)
        row = accounts.password_credentials(name)
        user, salt, expected = row or (None, bytes(16), bytes(32))
        valid = secrets.compare_digest(await derive(password, salt), expected)
        if not valid or user is None or accounts.password_credentials(name) != row:
            raise HTTPException(401, "Incorrect account or password.")
        return user

    @app.post("/portal/api/password-register")
    async def register(request: Request):
        body = await read(request, {"username": 100, "password": 256, "confirmation": 256})
        name, password = body["username"].strip(), body["password"]
        if not name or not name.isprintable():
            raise HTTPException(400, "Enter a valid account name.")
        if len(password) < 8 or password != body["confirmation"]:
            raise HTTPException(400, "Passwords must match and contain at least eight characters.")
        auth.limit_attempts(attempts, request.client.host)
        salt = secrets.token_bytes(16)
        user = accounts.register_password(name, salt, await derive(password, salt))
        return session_response(request, auth.personal_session(user))

    @app.post("/portal/api/password-login")
    async def login(request: Request):
        body = await read(request, {"username": 100, "password": 256})
        user = await verify(body["username"].strip(), body["password"], request.client.host)
        return session_response(request, auth.personal_session(user))

    return verify
