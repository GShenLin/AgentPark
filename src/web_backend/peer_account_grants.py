"""Device owners can inspect and revoke grants from the physical desktop."""
import json
from urllib.parse import urlsplit
from typing import Annotated

from fastapi import HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from src.peer_network.coordinator_tls import coordinator_pin
from src.peer_network.portal_sign_in import issue_member_access, issue_member_command
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlTransportError
from .request_access import is_local_desktop_request


class MemberRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    remove: str = Field(default="", pattern=r"^(?:[a-f0-9]{32})?$")


class Member(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    label: str = Field(min_length=1, max_length=258)


class Members(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    members: list[Member]


class MemberAccess(Member):
    read_only: bool


class AccessList(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    members: list[MemberAccess]


class AccessSetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    read_only: bool


def register_account_grants(app, domain):
    def desktop_service(request):
        if not is_local_desktop_request(request):
            raise HTTPException(403, "Manage authorized accounts directly on this computer.")
        service = domain.service
        if not service.coordinator_connected:
            raise HTTPException(409, "The device center is disconnected.")
        return service

    async def send(service, route, proof):
        endpoint = urlsplit(service.store.settings.signaling_url)
        url = f"https://{endpoint.netloc}/portal/api/{route}"
        try:
            response = await CurlHttpTransport().request_async(url=url, method="POST", follow_redirects=False,
                revocation_best_effort=True, pinned_spki_sha256=coordinator_pin(url),
                headers={"Content-Type": "application/json"},
                body=json.dumps({"proof": proof}).encode(), timeout_sec=12)
        except CurlTransportError as exc:
            raise HTTPException(502, "Device center connection failed.") from exc
        if response.status_code != 200:
            raise HTTPException(502, f"Device center refused account management (HTTP {response.status_code}).")
        return response.content

    @app.post("/api/peers/account-grants")
    async def account_grants(body: MemberRequest, request: Request):
        service = desktop_service(request)
        proof = issue_member_command(service.identity, service.coordinator_public_key, body.remove)
        return Members.model_validate_json(await send(service, "device-members", proof))

    @app.get("/api/peers/account-grants")
    async def account_permissions(request: Request):
        service = desktop_service(request)
        proof = issue_member_access(service.identity, service.coordinator_public_key, "", "list")
        return AccessList.model_validate_json(await send(service, "device-member-access", proof))

    @app.put("/api/peers/account-grants/{account}")
    async def set_account_access(account: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")],
                                 body: AccessSetting, request: Request):
        service = desktop_service(request)
        proof = issue_member_access(service.identity, service.coordinator_public_key, account,
                                    "restrict" if body.read_only else "restore")
        return AccessList.model_validate_json(await send(service, "device-member-access", proof))
