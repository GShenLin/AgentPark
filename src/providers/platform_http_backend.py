"""Platform HTTP backend hook for CurlHttpTransport on runtimes without system curl (e.g. Android APK)."""
from __future__ import annotations

from pathlib import Path
import threading
from typing import Iterable, Protocol, runtime_checkable

from .curl_types import CurlResponse


@runtime_checkable
class PlatformHttpBackend(Protocol):
    def request(
        self,
        *,
        url: str,
        method: str,
        headers: dict | None,
        body: bytes | None,
        timeout_sec: float,
        connect_timeout: float,
        follow_redirects: bool,
        trust_env: bool,
        cookie_file: str | None,
        max_response_bytes: int | None,
        cancel_event,
        cancel_source,
        ca_file: str | None,
        pinned_spki_sha256: bytes | None,
        output_file: Path | None,
    ) -> CurlResponse: ...

    def stream_post_lines(
        self,
        *,
        url: str,
        headers: dict,
        payload_json: str,
        timeout_sec: float,
        first_byte_timeout_sec: float | None,
        yield_all_lines: bool,
        cancel_source,
    ) -> Iterable[CurlResponse | str]: ...


_BACKEND_LOCK = threading.RLock()
_PLATFORM_BACKEND: PlatformHttpBackend | None = None


def register_platform_http_backend(backend: PlatformHttpBackend | None) -> None:
    if backend is not None and not isinstance(backend, PlatformHttpBackend):
        raise TypeError("HTTP platform backend must implement PlatformHttpBackend")
    global _PLATFORM_BACKEND
    with _BACKEND_LOCK:
        _PLATFORM_BACKEND = backend


def get_platform_http_backend() -> PlatformHttpBackend | None:
    with _BACKEND_LOCK:
        return _PLATFORM_BACKEND
