"""Response and error contracts shared by the existing curl transport."""
import json
from dataclasses import dataclass, field
from typing import Literal

from .provider_errors import ProviderTransportError


class CurlTransportError(ProviderTransportError):
    def __init__(self, message: str, *, curl_exit_code: int | None = None):
        super().__init__(message)
        self.curl_exit_code = curl_exit_code


class CurlTransportTimeout(CurlTransportError):
    """An application-enforced deadline, distinct from a native curl exit."""

    def __init__(self, message: str, *, phase: Literal["upload", "first_byte", "stream_idle", "request"]):
        if phase not in {"upload", "first_byte", "stream_idle", "request"}:
            raise ValueError("Invalid curl timeout phase.")
        super().__init__(message)
        self.phase = phase


def connection_failure_trigger(error: BaseException) -> str | None:
    """Recognize transport failures eligible for a different device exit.

    Deadlines, DNS, connect and handshake failures qualify. The caller must
    still reject replay once output or tool execution has started.
    """
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, CurlTransportTimeout):
            return f"timeout_{error.phase}"
        if isinstance(error, CurlTransportError) and error.curl_exit_code in {5, 6, 7, 28, 35, 97}:
            return f"curl_{error.curl_exit_code}"
        error = error.__cause__
    return None


class CurlNetworkError(CurlTransportError):
    """A connection failure reported by libcurl, with evidence for safe replay."""

    def __init__(self, message: str, *, unsent: bool, curl_exit_code: int | None = None):
        super().__init__(message, curl_exit_code=curl_exit_code)
        self.unsent = unsent


def curl_exit_error(code, message, *, request_bytes, redirects, connect_seconds):
    message = message or f"curl exit code: {code}"
    if code in {5, 6, 7, 18, 28, 35, 52, 55, 56, 92}:
        before_connect = code in {5, 6, 7, 35} or (code == 28 and connect_seconds == 0)
        unsent = request_bytes == 0 and redirects == 0 and before_connect
        return CurlNetworkError(message, unsent=unsent, curl_exit_code=code)
    return CurlTransportError(message, curl_exit_code=code)


class CurlHttpError(CurlTransportError):
    def __init__(self, response):
        self.status_code = response.status_code
        self.content = response.content
        self.headers = response.headers
        super().__init__(f"HTTP {self.status_code}: {response.body[:2000]}")


@dataclass(frozen=True)
class CurlResponse:
    body: str
    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    raw_body: bytes | None = field(default=None, repr=False)

    @property
    def content(self) -> bytes:
        return self.raw_body if self.raw_body is not None else self.body.encode("utf-8")

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise CurlHttpError(self)
        return self
