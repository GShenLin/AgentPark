from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
import json
import time
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from src.peer_network.contracts import BoardHttpRequest, PeerGrant
from src.peer_network.principal import BoundDeviceOwner, CloudBoardAdministrator, PeerPrincipal, WorkspaceBoardPrincipal
from src.workspace_accounts import workspace_accounts
from .workspace_account_api import is_standard_workspace_request
from .paired_board_access import allows_paired_request


MAX_HTTP_BODY = 4 * 1024 * 1024
BOARD_RESPONSE_HEADERS = {
    "content-type", "content-disposition", "content-range", "accept-ranges", "content-length",
    "cross-origin-resource-policy", "x-content-type-options",
}


def allowed_board_request(method: str, path: str) -> bool:
    if "\\" in path or any(part in {".", ".."} for part in path.split("/")):
        return False
    if method in {"GET", "POST", "PUT", "PATCH", "DELETE"} and path.startswith("/api/"):
        return True
    return method == "GET" and path.startswith("/memories/")


def result(status: int, body: bytes, headers: dict[str, str]) -> dict:
    return {"status": status, "headers": headers, "body": base64.b64encode(body).decode("ascii")}


class PeerBoardHttp:
    """Dispatch authenticated Board requests without spoofing loopback origin."""

    def __init__(self, core, app):
        self.core = core
        self.app = app
        self.undo_owners: dict[str, tuple[str, float]] = {}

    async def __call__(self, browser_id: str, http: BoardHttpRequest, *,
                       personal_account: str | None = None, workspace_grant: str | None = None,
                       read_only: bool = False, peer_grant: PeerGrant | None = None) -> dict:
        url = urlsplit(http.path)
        path = unquote(url.path)
        if url.scheme or url.netloc or url.fragment or not allowed_board_request(http.method, path):
            return result(403, b'{"detail":"This endpoint is not available through the cloud Board."}', {"content-type": "application/json"})
        account = None
        if workspace_grant is not None:
            account = await run_in_threadpool(workspace_accounts.authenticate_phone_grant, workspace_grant)
            if account is None:
                return result(401, b'{"detail":"The workspace account session expired. Scan a new sign-in code."}',
                              {"content-type": "application/json"})
            account = replace(account, developer=not read_only)
        if read_only and (http.method != "GET" or not is_standard_workspace_request(http.method, path)):
            return result(403, b'{"detail":"This device is read-only."}', {"content-type": "application/json"})
        if peer_grant is not None:
            if peer_grant.peer_id != browser_id or not allows_paired_request(peer_grant, http.method, path):
                return result(403, b'{"detail":"This operation is not shared with this device."}',
                              {"content-type": "application/json"})
            principal_type = PeerPrincipal if peer_grant.read_only else BoundDeviceOwner
            state = {"peer_principal": principal_type(browser_id, peer_grant.name),
                     "device_read_only": peer_grant.read_only, "shared_graph_ids": frozenset(peer_grant.graph_ids),
                     "paired_peer": True}
        elif account is not None:
            state = {"peer_principal": WorkspaceBoardPrincipal(browser_id, account.username),
                     "workspace_account_selected": True, "workspace_account": account}
        elif personal_account:
            principal_type = PeerPrincipal if read_only else BoundDeviceOwner
            state = {"peer_principal": principal_type(personal_account, "AgentPark " + personal_account[:8]),
                     "device_read_only": read_only}
        else:
            state = {"peer_principal": CloudBoardAdministrator(browser_id, "Cloud Board administrator")}
        self.undo_owners = {token: owner for token, owner in self.undo_owners.items() if owner[1] > time.time()}
        undo_token = path.removeprefix("/api/undo/") if path.startswith("/api/undo/") else None
        if undo_token is not None and self.undo_owners.get(undo_token, (None, 0))[0] != browser_id:
            return result(403, b'{"detail":"Only deletions from this Board session can be undone."}', {"content-type": "application/json"})
        body = base64.b64decode(http.body, validate=True)
        if len(body) > MAX_HTTP_BODY:
            raise ValueError("Board request body exceeds 4 MiB.")
        headers = {key.lower(): value for key, value in http.headers.items()
                   if key.lower() in {"content-type", "last-event-id", "range"}}
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": http.method, "scheme": "https", "path": path,
                 "raw_path": path.encode(), "query_string": url.query.encode(), "root_path": "",
                 "server": ("peer-board", 443), "client": ("portal:" + browser_id, 0),
                 "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
                 "state": state}
        if path == "/api/app/events/stream":
            return await self.event_poll(Request(scope), headers.get("last-event-id"))
        status, response_headers, data = 500, {}, bytearray()
        received = False
        done = asyncio.Event()

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal status, response_headers
            if message["type"] == "http.response.start":
                status = message["status"]
                response_headers = {key.decode().lower(): value.decode() for key, value in message["headers"]
                                    if key.decode().lower() in BOARD_RESPONSE_HEADERS}
            elif message["type"] == "http.response.body":
                data.extend(message.get("body", b""))
                if len(data) > MAX_HTTP_BODY:
                    raise ValueError("Board response exceeds 4 MiB. Narrow the request.")
                if not message.get("more_body", False):
                    done.set()

        async with asyncio.timeout(40):
            await self.app(scope, receive, send)
        if 200 <= status < 300:
            if undo_token is not None:
                self.undo_owners.pop(undo_token, None)
            if response_headers.get("content-type", "").startswith("application/json"):
                payload = json.loads(data)
                token = payload.get("undo_token") if isinstance(payload, dict) else None
                if isinstance(token, str) and token:
                    self.undo_owners[token] = (browser_id, time.time() + 3600)
        return result(status, bytes(data), response_headers)

    async def event_poll(self, request: Request, cursor: str | None) -> dict:
        if cursor is None:
            version = self.core.graph_events.get_global_version()
            event = {"event": "stream_snapshot", "stream_snapshot": True, "global_version": version}
        else:
            if not cursor.isdigit() or len(cursor) > 20:
                raise ValueError("Invalid Board event cursor.")
            version = int(cursor)
            event = await self.core.graph_events.wait_for_global_change_async(version, timeout=15.0)
            if event is not None:
                version = int(event["global_version"])
                if event.get("event") != "stream_gap":
                    graph_id = str(event.get("graph_id") or self.core.default_graph_id)
                    try:
                        self.core.graph_api.require_graph_visible(graph_id, request)
                        if event.get("event") == "node_live":
                            node_id = str(event.get("node_instance_id") or event.get("node_id") or "")
                            self.core.node_ops.require_node_visible(node_id, graph_id, request)
                        event = self.core.graph_api.sanitize_graph_event_for_request(graph_id, event, request)
                        event["global_version"] = version
                    except HTTPException as exc:
                        if exc.status_code != 404:
                            raise
                        event = None
        data = f"id: {version}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n" if event is not None else ": keep-alive\n\n"
        return result(200, data.encode(), {"content-type": "text/event-stream", "x-peer-event-cursor": str(version)})
