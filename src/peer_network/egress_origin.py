"""Origin-side failover and a single-use curl connection override."""
import asyncio
from concurrent.futures import CancelledError as FutureCancelled, TimeoutError as FutureTimeout
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import sqlite3
import time
from uuid import uuid4

from src.egress_contracts import overload_trigger, register_egress_hooks
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested

from .egress import EgressUnavailable
from .egress_contract import HttpsEgressRoute, OPEN_SECONDS, https_egress_host


LOG = logging.getLogger(__name__)
_ORIGIN = ContextVar("peer_egress_origin", default=None)
_ROUTE = ContextVar("peer_egress_curl_route", default=None)


def capture_egress_origin() -> tuple[object | None, str]:
    """Carry only the node's routing identity across a local HTTP thread."""
    return _ORIGIN.get() or (None, "")


@contextmanager
def egress_origin_scope(service, source: str):
    token = _ORIGIN.set((service, source) if service is not None else None)
    try:
        yield
    finally:
        _ORIGIN.reset(token)


@dataclass
class _SingleRoute:
    route: HttpsEgressRoute
    used: bool = False


def using_peer_route() -> bool:
    return _ROUTE.get() is not None


def take_curl_egress_args(url: str) -> list[str] | None:
    active = _ROUTE.get()
    if active is None or active.used:
        return None
    args = active.route.curl_args(url)
    active.used = True
    return args


def overload_trigger(status: int, code: str = "") -> str | None:
    if status in {401, 403, 429} or code in {
        "insufficient_quota", "bio_policy", "cyber_policy", "invalid_prompt", "context_length_exceeded",
    }:
        return None
    if code == "server_is_overloaded" and (status == 0 or status >= 500):
        return code
    return "503" if status == 503 else None


@dataclass
class RoutedAttempt:
    service: object
    tunnel: object
    route: HttpsEgressRoute
    event_id: str
    finished: bool = False

    @contextmanager
    def activate(self):
        token = _ROUTE.set(_SingleRoute(self.route))
        try:
            yield
        finally:
            _ROUTE.reset(token)

    def finish(self, outcome: str) -> None:
        if self.finished:
            return
        self.finished = True
        loop = self.service.event_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self.service.egress.close, self.tunnel)
        _journal(self.service.egress_journal.finish, self.event_id, outcome)


def _journal(operation, *args) -> bool:
    try:
        operation(*args)
        return True
    except sqlite3.Error:
        LOG.exception("Unable to write peer egress diagnostics.")
        return False


class EgressRetry:
    def __init__(self):
        self.origin = _ORIGIN.get()
        self.attempted = False
        self.tried_peers: set[str] = set()

    def start(self, url: str, trigger: str, *, safe: bool, cancel_source=None,
              supported_transport: bool = True, next_peer: bool = False) -> RoutedAttempt | None:
        if self.origin is None:
            return None
        service, source = self.origin
        host = https_egress_host(url)
        event_id = uuid4().hex
        journal = service.egress_journal
        if not _journal(journal.start, event_id, host or "", source, trigger):
            return None

        outcome = None
        if not safe:
            outcome = "output_started"
        elif not supported_transport:
            outcome = "unsupported_transport"
        elif host is None:
            outcome = "unsupported_destination"
        elif self.attempted and not next_peer:
            outcome = "already_attempted"
        if outcome:
            _journal(journal.finish, event_id, outcome)
            return None
        loop = service.event_loop
        if loop is None or not loop.is_running():
            _journal(journal.finish, event_id, "unavailable")
            return None

        deadline = time.monotonic() + OPEN_SECONDS + 5

        async def connect():
            nonlocal event_id, deadline
            candidates = [target for target in service.egress.candidates() if target.peer_id not in self.tried_peers]
            if not candidates:
                return None
            deadline = time.monotonic() + len(candidates) * OPEN_SECONDS + 5
            for index, target in enumerate(candidates):
                if index:
                    event_id = uuid4().hex
                    if not await asyncio.to_thread(_journal, journal.start, event_id, host, source, trigger):
                        raise EgressUnavailable("The route could not be recorded.")
                self.tried_peers.add(target.peer_id)
                if not await asyncio.to_thread(_journal, journal.target, event_id, target.peer_id, target.name):
                    raise EgressUnavailable("The route could not be recorded.")
                try:
                    return await service.egress.open(target.peer_id, host)
                except EgressUnavailable:
                    # A different device is safe to try before curl has sent the request.
                    await asyncio.to_thread(_journal, journal.finish, event_id, "connection_failed")
                    continue
            raise EgressUnavailable("No participating peer could open the upstream connection.")

        future = asyncio.run_coroutine_threadsafe(connect(), loop)

        def abandon():
            if not future.cancel() and future.done() and not future.cancelled() and future.exception() is None:
                connection = future.result()
                if connection is not None and loop.is_running():
                    loop.call_soon_threadsafe(service.egress.close, connection[0])

        try:
            while True:
                raise_if_cancel_requested(cancel_source)
                if not loop.is_running() or time.monotonic() >= deadline:
                    abandon()
                    raise EgressUnavailable("Timed out while opening the peer tunnel.")
                try:
                    connection = future.result(.05)
                except FutureTimeout:
                    if future.done():
                        raise
                    continue
                break
        except CancellationRequested:
            abandon()
            _journal(journal.finish, event_id, "cancelled")
            raise
        except (EgressUnavailable, FutureCancelled):
            self.attempted = True
            _journal(journal.finish, event_id, "unavailable")
            return None
        except Exception:
            _journal(journal.finish, event_id, "failed")
            raise
        if connection is None:
            _journal(journal.finish, event_id, "no_peer")
            return None
        self.attempted = True
        tunnel, route = connection
        _journal(journal.forward, event_id)
        return RoutedAttempt(service, tunnel, route, event_id)


register_egress_hooks(
    take_curl_args=take_curl_egress_args,
    using_peer_route=using_peer_route,
    egress_retry_factory=EgressRetry,
)
