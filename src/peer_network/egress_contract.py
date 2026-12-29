"""Wire limits and exact destination matching for the device egress tunnel."""
from dataclasses import dataclass
from ipaddress import ip_address
import re
from urllib.parse import urlsplit


EGRESS_CHANNEL = "agentpark.egress.v1"
EGRESS_LOAD_CHANNEL = "agentpark.egress.load.v1"
MODEL_CHANNEL = "agentpark.models.v1"
TUNNEL_CAPACITY = 8
PER_PEER_CAPACITY = 2
OPEN_SECONDS = 8
TUNNEL_SECONDS = 600
CHUNK_BYTES = 16_384
WINDOW_CHUNKS = 16
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"(?:{_LABEL}\.)+{_LABEL}")


def egress_hostname(value: str) -> str:
    host = value.strip().lower().removesuffix(".")
    if len(host) > 253 or _DOMAIN.fullmatch(host) is None:
        raise ValueError("Egress destinations must be public HTTPS hostnames.")
    try:
        ip_address(host)
    except ValueError:
        return host
    raise ValueError("IP addresses are not allowed as egress destinations.")


def https_egress_host(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme == "https" and host and not parts.username and not parts.password
                and parts.port in (None, 443)):
            return egress_hostname(host)
    except ValueError:
        return None
    return None


@dataclass(frozen=True)
class HttpsEgressRoute:
    host: str
    local_port: int

    def curl_args(self, url: str) -> list[str]:
        if https_egress_host(url) != self.host:
            raise ValueError("The egress tunnel is bound to a different HTTPS hostname.")
        # --connect-to changes only the socket destination, leaving Host, SNI,
        # certificate validation and the HTTP body with the origin request.
        target = urlsplit(url).hostname
        return ["--noproxy", "*", "--connect-to", f"{target}:443:127.0.0.1:{self.local_port}"]
