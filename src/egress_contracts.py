"""Layer 0 egress routing hooks so providers stay independent of peer_network."""
from __future__ import annotations

from typing import Any, Callable


class _NullEgressRetry:
    origin = None

    def start(self, *args, **kwargs):
        return None


_TAKE_CURL_ARGS: Callable[[str], list[str] | None] | None = None
_USING_PEER_ROUTE: Callable[[], bool] | None = None
_EGRESS_RETRY_FACTORY: Callable[[], Any] | None = None


def register_egress_hooks(
    *,
    take_curl_args: Callable[[str], list[str] | None],
    using_peer_route: Callable[[], bool],
    egress_retry_factory: Callable[[], Any],
) -> None:
    global _TAKE_CURL_ARGS, _USING_PEER_ROUTE, _EGRESS_RETRY_FACTORY
    _TAKE_CURL_ARGS = take_curl_args
    _USING_PEER_ROUTE = using_peer_route
    _EGRESS_RETRY_FACTORY = egress_retry_factory


def take_curl_egress_args(url: str) -> list[str] | None:
    return _TAKE_CURL_ARGS(url) if _TAKE_CURL_ARGS is not None else None


def using_peer_route() -> bool:
    return bool(_USING_PEER_ROUTE()) if _USING_PEER_ROUTE is not None else False


def create_egress_retry():
    return _EGRESS_RETRY_FACTORY() if _EGRESS_RETRY_FACTORY is not None else _NullEgressRetry()


def overload_trigger(status: int, code: str = "") -> str | None:
    if status in {401, 403, 429} or code in {
        "insufficient_quota", "bio_policy", "cyber_policy", "invalid_prompt", "context_length_exceeded",
    }:
        return None
    if code == "server_is_overloaded" and (status == 0 or status >= 500):
        return code
    return "503" if status == 503 else None


__all__ = [
    "create_egress_retry",
    "overload_trigger",
    "register_egress_hooks",
    "take_curl_egress_args",
    "using_peer_route",
]
