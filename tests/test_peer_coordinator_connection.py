"""Verify proxy preference, bounded direct retry, and non-replayed sessions."""
import asyncio
import socket
import ssl
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidProxyMessage, InvalidProxyStatus, InvalidStatus
from websockets.http11 import Response
from websockets.datastructures import Headers

from src.peer_network import coordinator_connection as transport


URL = 'wss://203.0.113.10/connect'


def test_reconnect_message_distinguishes_certificate_errors_without_disclosing_details():
    error = ssl.SSLCertVerificationError("private details")
    for cause in (error, transport.CoordinatorConnectionError(TimeoutError(), error)):
        message = transport.reconnect_message(cause)
        assert "证书验证失败" in message and "private details" not in message
    assert "连接超时" in transport.reconnect_message(TimeoutError())
    assert "拒绝连接" in transport.reconnect_message(ConnectionRefusedError())
    assert "证书" not in transport.reconnect_message(ValueError("private details"))


def mock_transport(monkeypatch, side_effect, proxy='http://127.0.0.1:7890'):
    monkeypatch.setattr(transport, 'get_proxy', lambda uri: proxy)
    connector = AsyncMock(side_effect=side_effect)
    monkeypatch.setattr(transport, 'connect', connector)
    return connector


def test_healthy_proxy_is_used_without_direct_attempt(monkeypatch):
    connection = AsyncMock()
    connector = mock_transport(monkeypatch, [connection])

    async def scenario():
        async with transport.coordinator_connection(URL) as opened:
            assert opened is connection

    asyncio.run(scenario())
    assert connector.await_count == 1
    assert connector.call_args.kwargs['proxy'] == 'http://127.0.0.1:7890'
    connection.close.assert_awaited_once()


@pytest.mark.parametrize('error', [
    ConnectionRefusedError(10061, 'refused'), TimeoutError('timed out'),
    socket.gaierror(-2, 'proxy name failed'), ConnectionResetError('reset'),
    InvalidProxyMessage('invalid response'),
    InvalidProxyStatus(Response(407, 'Proxy Authentication Required', Headers())),
])
def test_proxy_transport_failure_tries_direct_once(monkeypatch, caplog, error):
    connection = AsyncMock()
    connector = mock_transport(monkeypatch, [error, connection],
                               'http://private-user:private-password@127.0.0.1:7890')

    async def scenario():
        async with transport.coordinator_connection(URL) as opened:
            assert opened is connection

    asyncio.run(scenario())
    assert connector.await_count == 2
    assert connector.call_args_list[1].kwargs['proxy'] is None
    assert 'trying direct once' in caplog.text
    assert 'private-user' not in caplog.text and 'private-password' not in caplog.text
    connection.close.assert_awaited_once()


@pytest.mark.parametrize('error', [
    ssl.SSLCertVerificationError('untrusted certificate'), ssl.SSLError('TLS failed'),
    InvalidStatus(Response(403, 'Forbidden', Headers())),
    ValueError('invalid configuration'), ImportError('missing SOCKS dependency'),
    asyncio.CancelledError(),
])
def test_non_transport_failure_never_switches_route(monkeypatch, error):
    connector = mock_transport(monkeypatch, [error])

    async def scenario():
        with pytest.raises(type(error)):
            async with transport.coordinator_connection(URL):
                pytest.fail('must not open')

    asyncio.run(scenario())
    assert connector.await_count == 1


def test_no_proxy_does_not_retry_direct_failure(monkeypatch):
    error = ConnectionRefusedError('direct refused')
    connector = mock_transport(monkeypatch, [error], proxy=None)

    async def scenario():
        with pytest.raises(ConnectionRefusedError):
            async with transport.coordinator_connection(URL):
                pytest.fail('must not open')

    asyncio.run(scenario())
    assert connector.await_count == 1


def test_both_failures_are_preserved(monkeypatch):
    proxy_error, direct_error = ConnectionRefusedError(10061, 'refused'), TimeoutError()
    connector = mock_transport(monkeypatch, [proxy_error, direct_error])

    async def scenario():
        with pytest.raises(transport.CoordinatorConnectionError) as raised:
            async with transport.coordinator_connection(URL):
                pytest.fail('must not open')
        assert raised.value.proxy_error is proxy_error
        assert raised.value.direct_error is direct_error
        assert raised.value.__cause__ is direct_error
        assert 'ConnectionRefusedError' in str(raised.value)
        assert 'TimeoutError' in str(raised.value)

    asyncio.run(scenario())
    assert connector.await_count == 2


@pytest.mark.parametrize('error', [PermissionError('rejected'), ConnectionResetError('lost'),
                                  asyncio.CancelledError()])
def test_open_session_errors_do_not_replay(monkeypatch, error):
    connection = AsyncMock()
    connector = mock_transport(monkeypatch, [connection])

    async def scenario():
        with pytest.raises(type(error)):
            async with transport.coordinator_connection(URL):
                raise error

    asyncio.run(scenario())
    assert connector.await_count == 1
    connection.close.assert_awaited_once()


def test_real_failed_proxy_then_recovered_proxy(monkeypatch, caplog):
    async def scenario():
        async def echo(ws):
            async for message in ws:
                await ws.send(message)

        # Reserve an unused local proxy port, then bring it online for round two.
        with socket.socket() as proxy_socket:
            proxy_socket.bind(('127.0.0.1', 0))
            proxy_socket.setblocking(False)
            proxy_url = f'http://127.0.0.1:{proxy_socket.getsockname()[1]}'
            monkeypatch.setenv('ws_proxy', proxy_url)
            monkeypatch.setenv('WS_PROXY', proxy_url)
            monkeypatch.setenv('no_proxy', '')
            monkeypatch.setenv('NO_PROXY', '')
            async with serve(echo, '127.0.0.1', 0) as server:
                port = server.sockets[0].getsockname()[1]
                url = f'ws://127.0.0.1:{port}/connect'
                async with transport.coordinator_connection(url) as ws:
                    await ws.send('direct')
                    assert await ws.recv() == 'direct'
                assert 'connected directly' in caplog.text
                caplog.clear()
                requests = []
                finished = asyncio.Event()

                async def tunnel(reader, writer):
                    upstream_writer = None
                    try:
                        requests.append(await reader.readuntil(b'\r\n\r\n'))
                        upstream_reader, upstream_writer = await asyncio.open_connection('127.0.0.1', port)
                        writer.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
                        await writer.drain()

                        async def copy(source, target):
                            try:
                                while data := await source.read(65536):
                                    target.write(data)
                                    await target.drain()
                            finally:
                                target.close()

                        await asyncio.gather(copy(reader, upstream_writer), copy(upstream_reader, writer))
                    finally:
                        writer.close()
                        await writer.wait_closed()
                        if upstream_writer is not None:
                            upstream_writer.close()
                            await upstream_writer.wait_closed()
                        finished.set()

                async with await asyncio.start_server(tunnel, sock=proxy_socket):
                    async with transport.coordinator_connection(url) as ws:
                        await ws.send('proxy recovered')
                        assert await ws.recv() == 'proxy recovered'
                    await asyncio.wait_for(finished.wait(), 3)
                assert len(requests) == 1
                assert requests[0].startswith(f'CONNECT 127.0.0.1:{port} HTTP/1.1'.encode())
                assert 'trying direct' not in caplog.text

    asyncio.run(scenario())


def test_untrusted_tls_certificate_reports_clear_coordinator_error(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from src.peer_network import service as peer_service
    from src.peer_network.contracts import DeviceSetup

    @asynccontextmanager
    async def failing_connection(*args, **kwargs):
        raise ssl.SSLCertVerificationError('certificate verify failed')
        yield

    monkeypatch.setattr(peer_service, 'coordinator_connection', failing_connection)
    svc = peer_service.PeerNetworkService(tmp_path, lambda grant, call: None)
    svc.store.settings = DeviceSetup(enabled=True, server_ip='203.0.113.10').connection_settings()

    async def scenario():
        recorded = asyncio.Event()
        real_sleep = asyncio.sleep

        async def stop_after_first_retry(delay):
            recorded.set()
            await real_sleep(60)

        monkeypatch.setattr(peer_service.asyncio, 'sleep', stop_after_first_retry)
        task = asyncio.create_task(svc.run())
        await asyncio.wait_for(recorded.wait(), 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert 'TLS 证书不受本机信任' in svc.coordinator_error
    assert svc.enrollment_state == 'disconnected'
