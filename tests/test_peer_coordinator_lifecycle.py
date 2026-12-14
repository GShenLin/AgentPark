"""Exercise failure isolation and automatic recovery over real local WebSockets."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.server import serve
from websockets.protocol import State

from src.peer_network import connection_cleanup, coordinator_session, service as service_module
from src.peer_network.connections import Link
from src.peer_network.coordinator_session import CoordinatorSession
from src.peer_network.identity import DeviceIdentity
from src.peer_network.service import PeerNetworkService
from src.runtime_supervision import runtime_supervisor


async def wait_until(predicate, seconds=5):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(.01)


async def handshake(ws, service, coordinator):
    await ws.send(json.dumps({"kind": "challenge", "challenge": "lifecycle-test"}))
    await ws.recv()
    await ws.send(json.dumps({"kind": "ready", "peer_id": service.identity.peer_id,
        "coordinator_public_key": coordinator.public_key,
        "ice": {"ice_servers": [], "expires_at": int(time.time()) + 3600}}))
    assert json.loads(await ws.recv())["kind"] == "pairing_subscribe"
    assert json.loads(await ws.recv())["kind"] == "remote_publish"


def capture_events(monkeypatch):
    events = []
    monkeypatch.setattr(runtime_supervisor, "record", lambda event, **fields: events.append((event, fields)))
    return events


def test_stalled_board_cleanup_does_not_hide_disconnect_or_block_reconnect(tmp_path, monkeypatch):
    events = capture_events(monkeypatch)
    monkeypatch.setattr(connection_cleanup, "CLOSE_TIMEOUT", .08)
    monkeypatch.setattr(service_module.random, "uniform", lambda *_: .01)

    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        coordinator = DeviceIdentity(Ed25519PrivateKey.generate())
        started = asyncio.Event()
        recovered = asyncio.Event()
        cleanup_cancelled = asyncio.Event()
        attempts = 0

        async def stalled_close():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_cancelled.set()

        endpoint.connections.links["browser"] = Link("test", SimpleNamespace(
            close=stalled_close, connectionState="connected"), 0, portal=True)
        endpoint.portal_tickets["browser"] = SimpleNamespace(expires_at=time.time() + 3600)

        async def handler(ws):
            nonlocal attempts
            attempts += 1
            await handshake(ws, endpoint, coordinator)
            if attempts == 1:
                await ws.send(json.dumps({"kind": "portal_close", "peer_id": "browser"}))
                await started.wait()
                await ws.close(code=1012)
            else:
                recovered.set()
                await ws.wait_closed()

        async with serve(handler, "127.0.0.1", 0) as server:
            endpoint.store.settings.enabled = True
            endpoint.store.settings.signaling_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            try:
                await endpoint.start()
                await asyncio.wait_for(recovered.wait(), 3)
                assert endpoint.coordinator_connected
                assert attempts == 2
                assert "browser" not in endpoint.connections.links
                await asyncio.wait_for(cleanup_cancelled.wait(), 1)
            finally:
                await endpoint.stop()
        assert not endpoint.coordinator_connected
        assert endpoint.enrollment_state == "disconnected"
        assert not endpoint.connections.cleanup.tasks

    asyncio.run(scenario())
    names = [event for event, _ in events]
    assert names.count("peer_coordinator_connected") == 2
    assert "peer_coordinator_disconnected" in names
    assert "peer_coordinator_retry_scheduled" in names
    assert "peer_transport_cleanup_failed" in names
    assert any("1012" in fields.get("error", "") for _, fields in events)


def test_peer_workers_preserve_order_and_isolate_slow_peers(tmp_path, monkeypatch):
    capture_events(monkeypatch)

    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        session = CoordinatorSession(endpoint, None, "generation")
        entered = asyncio.Event()
        release = asyncio.Event()
        other_done = asyncio.Event()
        seen = []

        async def accept(signal):
            if signal["n"] == 1:
                entered.set()
                await release.wait()
            seen.append(signal["n"])
            if signal["n"] == 3:
                other_done.set()

        endpoint.connections.accept = accept
        async with asyncio.TaskGroup() as group:
            session.group = group
            session.submit("a", "signal", {"signal": {"n": 1}})
            session.submit("a", "signal", {"signal": {"n": 2}})
            await entered.wait()
            session.submit("b", "signal", {"signal": {"n": 3}})
            await asyncio.wait_for(other_done.wait(), 1)
            assert seen == [3]
            release.set()
        assert seen == [3, 1, 2]
        assert not session.inboxes and not endpoint.connections._locks

    asyncio.run(scenario())


def test_generation_cancels_pending_signals_and_revokes_closed_portal(tmp_path, monkeypatch):
    capture_events(monkeypatch)

    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        session = CoordinatorSession(endpoint, None, "old")
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        seen = []

        async def accept(packet):
            seen.append(packet["n"])
            endpoint.portal_tickets["browser"] = object()
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        endpoint.accept_portal = accept
        with pytest.raises(ExceptionGroup):
            async with asyncio.TaskGroup() as group:
                session.group = group
                session.submit("browser", "portal_signal", {"n": 1})
                await entered.wait()
                session.submit("browser", "portal_signal", {"n": 2})
                session.submit("browser", "portal_close", {})
                assert "browser" not in endpoint.portal_tickets
                raise ConnectionError("closed generation")
        assert seen == [1] and cancelled.is_set()
        assert not session.inboxes

    asyncio.run(scenario())


def test_queue_overflow_is_explicit_and_bounded(tmp_path, monkeypatch):
    capture_events(monkeypatch)
    monkeypatch.setattr(coordinator_session, "MAX_PENDING_SIGNALS", 2)

    async def scenario():
        session = CoordinatorSession(PeerNetworkService(tmp_path, None), None, "bounded")
        with pytest.raises(ExceptionGroup) as raised:
            async with asyncio.TaskGroup() as group:
                session.group = group
                for _ in range(3):
                    session.submit("a", "signal", {"signal": {}})
        assert any("queue overflow" in str(e) for e in raised.value.exceptions)

    asyncio.run(scenario())


def test_maintenance_failure_terminates_generation(tmp_path, monkeypatch):
    capture_events(monkeypatch)

    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        endpoint.socket = SimpleNamespace(state=State.OPEN)
        endpoint.enrollment_state = "approved"
        endpoint.remote.publish = AsyncMock(side_effect=RuntimeError("publication failed"))
        session = CoordinatorSession(endpoint, endpoint.socket, "failed")
        cancelled = asyncio.Event()

        async def wait_for_data():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        session.receive = wait_for_data
        with pytest.raises(ExceptionGroup):
            await asyncio.wait_for(session.run(), 1)
        assert cancelled.is_set()
        assert not endpoint.coordinator_connected
        assert endpoint.enrollment_state == "disconnected"

    asyncio.run(scenario())


@pytest.mark.parametrize("state", [State.CLOSING, State.CLOSED])
def test_closed_socket_never_reports_online(tmp_path, state):
    endpoint = PeerNetworkService(tmp_path, None)
    endpoint.socket = SimpleNamespace(state=state)
    assert endpoint.status()["coordinator_connected"] is False


def test_old_negotiation_cannot_send_on_reconnected_socket(tmp_path):
    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        old = SimpleNamespace(state=State.CLOSED, send=AsyncMock())
        current = SimpleNamespace(state=State.OPEN, send=AsyncMock())
        endpoint.socket = current
        with pytest.raises(ConnectionError, match="has ended"):
            await endpoint.send_signal("offer", "a" * 64, "b" * 32, coordinator=old)
        old.send.assert_not_awaited()
        current.send.assert_not_awaited()
    asyncio.run(scenario())


def test_cleanup_that_suppresses_cancellation_cannot_block_shutdown(tmp_path, monkeypatch):
    events = capture_events(monkeypatch)
    monkeypatch.setattr(connection_cleanup, "CLOSE_TIMEOUT", .02)
    monkeypatch.setattr(connection_cleanup, "MAX_PENDING_CLEANUPS", 1)

    async def scenario():
        endpoint = PeerNetworkService(tmp_path, None)
        release = asyncio.Event()
        cancelled = asyncio.Event()

        async def stubborn_close():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

        endpoint.connections.links["browser"] = Link("test", SimpleNamespace(close=stubborn_close), 0)
        try:
            await asyncio.wait_for(endpoint.connections.close(), .5)
            await asyncio.wait_for(cancelled.wait(), .5)
            assert len(endpoint.connections.cleanup.tasks) == 1
            with pytest.raises(ConnectionError, match="resource limit"):
                endpoint.connections.cleanup.require_capacity()
            assert not endpoint.connections.links
        finally:
            release.set()
            await wait_until(lambda: not endpoint.connections.cleanup.tasks)
        assert not endpoint.connections.cleanup.monitors

    asyncio.run(scenario())
    assert any(event == "peer_transport_cleanup_failed" and fields["pending_stack"] for event, fields in events)


def test_failure_log_is_durable_and_does_not_serialize_secrets(tmp_path, monkeypatch):
    from src import runtime_supervision
    from src.peer_network.diagnostics import record_failure
    monkeypatch.setattr(runtime_supervision, "get_workspace_root", lambda: str(tmp_path))
    private_message = "do-not-log-ticket-or-turn-credential"
    try:
        raise ValueError(private_message)
    except ValueError as exc:
        record_failure("peer_session_operation_failed", exc, peer_id="device", generation="test")
    content = (tmp_path / ".runtime" / "server-lifecycle.jsonl").read_text(encoding="utf-8")
    event = json.loads(content)
    assert event["error_type"] == "ValueError"
    assert event["generation"] == "test" and event["ts"] and event["pid"]
    assert "test_failure_log_is_durable" in event["traceback"]
    assert private_message not in content
