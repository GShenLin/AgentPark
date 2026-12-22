from __future__ import annotations

from typing import Annotated, Literal
from ipaddress import ip_address
import os
import re
import socket
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from .remote_contracts import RemoteRequest
from .device_chat_contracts import ChatPacket, ChatReadReceipt, ChatRecall, ChatTransfer


DeviceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
SyncOperation = Literal["catalog", "create-graph", "export", "blob-status", "blob-read", "blob-write", "prepare", "apply"]
BILLING_CHANNEL = "agentpark.billing.v1"
BILLING_TASK_CHANNEL = "agentpark.billing.tasks.v1"
BILLING_OPERATIONS = {BILLING_CHANNEL: "billing_month", BILLING_TASK_CHANNEL: "billing_day"}
REMOTE_DIRECTORY_CHANNEL = "agentpark.remote.directory.v1"


def default_device_name() -> str:
    configured = str(os.environ.get("AGENTPARK_DEVICE_NAME") or "").strip()[:100]
    if configured:
        return configured
    return socket.gethostname()[:100] or "AgentPark"


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PeerGrant(Contract):
    peer_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    name: str = Field(min_length=1, max_length=100)
    read_only: bool = False
    share_billing: bool = False
    graph_ids: list[str] = Field(default_factory=list, max_length=100)


_DOMAIN_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _validate_coordinator_host(value: str) -> str:
    value = value.strip()
    if not value:
        return value
    if "%" in value:
        raise ValueError("Scoped IP addresses are not supported.")
    try:
        return str(ip_address(value))
    except ValueError:
        pass
    host = value.lower()
    labels = host.split(".")
    if (len(host) > 253 or len(labels) < 2
            or not all(_DOMAIN_LABEL.fullmatch(label) for label in labels)
            or len(labels[-1]) < 2
            or not (labels[-1].isalpha() or labels[-1].startswith("xn--"))):
        raise ValueError(f"{value!r} is not a valid IP address or domain name.")
    return host


class DeviceSetup(Contract):
    enabled: bool = False
    server_ip: str = ""
    display_name: DeviceName = Field(default_factory=default_device_name)

    @field_validator("server_ip")
    @classmethod
    def validate_ip(cls, value: str) -> str:
        return _validate_coordinator_host(value)

    def connection_settings(self) -> "NetworkSettings":
        if self.enabled and not self.server_ip:
            raise ValueError("请填写授权服务器地址。")
        host = f"[{self.server_ip}]" if ":" in self.server_ip else self.server_ip
        return NetworkSettings(enabled=self.enabled, server_ip=self.server_ip,
                               signaling_url=f"wss://{host}/connect" if host else "",
                               stun_urls=[f"stun:{host}:3478"] if host else [],
                               display_name=self.display_name)


class NetworkSettings(Contract):
    """Internal transport configuration; the user-facing contract is DeviceSetup."""
    enabled: bool = True
    server_ip: str = ""
    signaling_url: str = ""
    display_name: DeviceName = Field(default_factory=default_device_name)
    portal_board: bool = True
    stun_urls: list[str] = Field(default_factory=list, max_length=4)

    @field_validator("signaling_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        if not value:
            return value
        url = urlsplit(value)
        local = url.hostname in {"127.0.0.1", "localhost", "::1"}
        if url.scheme != "wss" and not (local and url.scheme == "ws"):
            raise ValueError("Use wss:// for signaling; ws:// is allowed only on loopback.")
        if not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("Signaling URL must have a host and no credentials, query or fragment.")
        return value

    @field_validator("stun_urls")
    @classmethod
    def validate_stun(cls, values: list[str]) -> list[str]:
        for value in values:
            if not value.startswith("stun:") or len(value) > 255 or any(c.isspace() for c in value):
                raise ValueError("Discovery addresses must use stun:. TURN credentials are issued by the coordinator.")
        return values


class BoardHttpRequest(Contract):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(min_length=1, max_length=4096)
    headers: dict[str, str] = Field(default_factory=dict, max_length=8)
    body: str = Field(default="", max_length=5600000)


class PortalTicket(Contract):
    browser_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    target: str = Field(pattern=r"^[0-9a-f]{64}$")
    session_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    expires_at: int
    signature: str


class PersonalPortalTicket(PortalTicket):
    personal_account: str = Field(pattern=r"^[0-9a-f]{32}$")
    read_only: bool | None = None


class WorkspacePortalTicket(PortalTicket):
    workspace_grant: str = Field(pattern=r"^[0-9a-f]{32}$")


class SyncCall(Contract):
    operation: SyncOperation
    payload: dict = Field(default_factory=dict)


class PeerCall(Contract):
    operation: Literal["graphs", "nodes", "conversation", "message", "control", "agent_message", "board_http", "remote_workspace", "remote_directory", "device_chat", "billing_month", "billing_day", "node_sync"]
    billing_month: str | None = Field(default=None, pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    billing_day: str | None = Field(default=None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    chat: ChatPacket | None = None
    chat_transfer: ChatTransfer | None = None
    chat_read_receipt: ChatReadReceipt | None = None
    chat_recall: ChatRecall | None = None
    remote: RemoteRequest | None = None
    http: BoardHttpRequest | None = None
    sync: SyncCall | None = None
    graph_id: str = Field(default="", max_length=150)
    node_id: str = Field(default="", max_length=150)
    text: str = Field(default="", max_length=32000)
    action: Literal["", "stop"] = ""
    message_id: str = Field(default="", max_length=100, pattern=r"^[a-zA-Z0-9_-]*$")
    source_graph_id: str = Field(default="", max_length=150)
    source_node_id: str = Field(default="", max_length=150)


class WireRequest(Contract):
    version: Literal[1] = 1
    kind: Literal["request"] = "request"
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    call: PeerCall


class WireResponse(Contract):
    version: Literal[1] = 1
    kind: Literal["response"] = "response"
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    ok: bool
    result: dict | None = None
    error: str | None = None


class Signal(Contract):
    kind: Literal["connect", "offer", "answer"]
    session_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    target: str = Field(pattern=r"^[0-9a-f]{64}$")
    public_key: str = Field(min_length=40, max_length=60)
    expires_at: int
    sdp: str = Field(default="", max_length=64000)
    signature: str = Field(min_length=80, max_length=100)
