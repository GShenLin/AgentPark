"""Optional deployment-local coordinator identity shared by native clients."""
import hashlib
import ssl
from functools import partial
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import BaseModel, ConfigDict, Field
from websockets.asyncio.client import ClientConnection
from websockets.datastructures import HeadersLike
from websockets.http11 import USER_AGENT

from src.node_storage.runtime_paths import _get_runtime_root

COORDINATOR_PORT = 443


class CoordinatorPinScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    server_ip: IPv4Address | IPv6Address
    spki_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


def coordinator_pin(url: str) -> bytes | None:
    # Deployment trust is independent of the endpoint entered in device settings.
    target = urlsplit(url)
    if target.scheme not in {"https", "wss"} or target.port not in (None, COORDINATOR_PORT):
        return None
    path = Path(_get_runtime_root()) / "config" / "coordinator-pin.local.json"
    try:
        data = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    scope = CoordinatorPinScope.model_validate_json(data)
    return bytes.fromhex(scope.spki_sha256) if target.hostname == str(scope.server_ip) else None


class PinnedCoordinatorConnection(ClientConnection):
    def __init__(self, *args, expected_host: str, expected_pin: bytes, **kwargs):
        super().__init__(*args, **kwargs)
        self.expected_host = expected_host
        self.expected_pin = expected_pin

    async def handshake(self, additional_headers: HeadersLike | None = None,
                        user_agent_header: str | None = USER_AGENT) -> None:
        # Authenticate the TLS peer before even the HTTP Upgrade (which may carry a cookie).
        uri = self.protocol.uri
        tls = self.transport.get_extra_info("ssl_object")
        if not uri.secure or (uri.host, uri.port) != (self.expected_host, COORDINATOR_PORT) or tls is None:
            raise ssl.SSLCertVerificationError("Unexpected pinned coordinator endpoint")
        cert = x509.load_der_x509_certificate(tls.getpeercert(binary_form=True))
        spki = cert.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        if hashlib.sha256(spki).digest() != self.expected_pin:
            raise ssl.SSLCertVerificationError("Coordinator public key mismatch")
        await super().handshake(additional_headers, user_agent_header)


def coordinator_ws_options(url: str, tls: ssl.SSLContext | None = None) -> dict:
    pin = coordinator_pin(url)
    if pin is None:
        return {"ssl": tls} if tls is not None else {}
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    factory = partial(PinnedCoordinatorConnection, expected_host=urlsplit(url).hostname, expected_pin=pin)
    return {"ssl": context, "create_connection": factory}
