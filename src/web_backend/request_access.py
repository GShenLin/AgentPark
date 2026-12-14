from __future__ import annotations

import ipaddress

from fastapi import Request
from src.peer_network.principal import BoundDeviceOwner, CloudBoardAdministrator, WorkspaceBoardPrincipal


def is_cloud_board_administrator(request: Request | None) -> bool:
    return isinstance(getattr(getattr(request, "state", None), "peer_principal", None), CloudBoardAdministrator)


def has_owner_access(request: Request | None = None) -> bool:
    """Owner privileges are separate from the physical origin of a request."""
    state = getattr(request, "state", None)
    if getattr(state, "workspace_account_selected", False):
        return getattr(getattr(state, "workspace_account", None), "developer", False)
    return isinstance(getattr(state, "peer_principal", None), (CloudBoardAdministrator, BoundDeviceOwner)) or is_local_request(request)


def is_workspace_board_owner(request: Request) -> bool:
    return isinstance(getattr(request.state, "peer_principal", None), WorkspaceBoardPrincipal) and has_owner_access(request)


def is_local_request(request: Request | None = None) -> bool:
    if request is None:
        return True
    state = getattr(request, "state", None)
    if getattr(state, "workspace_account_selected", False) and not has_owner_access(request):
        return False
    client = getattr(request, "client", None)
    return _is_loopback_host(getattr(client, "host", None))


def is_local_desktop_request(request: Request) -> bool:
    """Native UI actions require a direct local client and local browser origin."""
    return is_local_request(request) and is_direct_desktop_request(request)


def is_direct_desktop_request(request: Request) -> bool:
    client = getattr(request, "client", None)
    if not _is_loopback_host(getattr(client, "host", None)) or getattr(request.state, "peer_principal", None) is not None:
        return False
    try:
        url = request.url
        if not _is_loopback_host(url.hostname):
            return False
    except ValueError:
        return False
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = request.headers.get("origin")
    return origin is None or origin == f"{url.scheme}://{url.netloc}"


def _is_loopback_host(host: str | None) -> bool:
    host = (host or "").strip()
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    return bool(address.version == 6 and address.ipv4_mapped is not None and address.ipv4_mapped.is_loopback)


__all__ = ["is_local_request", "is_local_desktop_request", "is_direct_desktop_request", "has_owner_access",
           "is_cloud_board_administrator", "is_workspace_board_owner"]
