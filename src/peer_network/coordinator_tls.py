"""Server identity shared by native clients of the built-in device coordinator."""
import base64
import hashlib
import ssl
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from websockets.asyncio.client import ClientConnection
from websockets.datastructures import HeadersLike
from websockets.http11 import USER_AGENT

COORDINATOR_HOST = "203.0.113.10"
COORDINATOR_PORT = 443
# SHA-256 of the DER SubjectPublicKeyInfo in the deployment's server CSR.
COORDINATOR_SPKI = base64.b64decode("NUNDU9iWniqrTYew6bGww5NjeTdtGhRWhBkApj5Sz7w=")


def coordinator_pin(url: str) -> bytes | None:
    target = urlsplit(url)
    if (target.scheme in {"https", "wss"} and target.hostname == COORDINATOR_HOST
            and target.port in (None, COORDINATOR_PORT)):
        return COORDINATOR_SPKI
    return None


class PinnedCoordinatorConnection(ClientConnection):
    async def handshake(self, additional_headers: HeadersLike | None = None,
                        user_agent_header: str | None = USER_AGENT) -> None:
        # Authenticate the TLS peer before even the HTTP Upgrade (which may carry a cookie).
        uri = self.protocol.uri
        tls = self.transport.get_extra_info("ssl_object")
        if not uri.secure or (uri.host, uri.port) != (COORDINATOR_HOST, COORDINATOR_PORT) or tls is None:
            raise ssl.SSLCertVerificationError("Unexpected pinned coordinator endpoint")
        cert = x509.load_der_x509_certificate(tls.getpeercert(binary_form=True))
        spki = cert.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        if hashlib.sha256(spki).digest() != COORDINATOR_SPKI:
            raise ssl.SSLCertVerificationError("Coordinator public key mismatch")
        await super().handshake(additional_headers, user_agent_header)


def coordinator_ws_options(url: str, tls: ssl.SSLContext | None = None) -> dict:
    if coordinator_pin(url) is None:
        return {"ssl": tls} if tls is not None else {}
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return {"ssl": context, "create_connection": PinnedCoordinatorConnection}
