"""Proxy policy, byte integrity, rejection, and lifecycle regression tests."""
import asyncio
import base64
import os
import socket

import pytest

from src.peer_network.egress import EgressUnavailable, open_public_tcp
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_tunnel import _bypasses_proxy


HOST = "model.example.test"
IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def clean_proxy(monkeypatch):
    for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY",
                "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(CurlHttpTransport, "_WINDOWS_PROXY_CACHE", "")


def _public_dns(monkeypatch, addresses=(IP,)):
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    async def resolve(host, *args, **kwargs):
        if host == HOST + ".":
            return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, 1, 6, "", (ip, 443))
                    for ip in addresses]
        return await original(host, *args, **kwargs)
    monkeypatch.setattr(loop, "getaddrinfo", resolve)


@pytest.mark.parametrize("source", ["system", "HTTPS_PROXY", "all_proxy"])
def test_http_proxy_uses_original_hostname_and_transfers_opaque_bytes(monkeypatch, source):
    async def scenario():
        _public_dns(monkeypatch)
        seen = []
        payload = b"\x16\x03\x03\xff\x00opaque TLS bytes"
        async def proxy(reader, writer):
            try:
                seen.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n\r\n" + payload)
                await writer.drain()
                seen.append(await reader.readexactly(len(payload)))
            finally:
                writer.close()
        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            proxy_url = f"http://user:p%40ss@127.0.0.1:{port}"
            if source == "system":
                monkeypatch.setattr(CurlHttpTransport, "system_proxy_if_unconfigured", classmethod(lambda cls: proxy_url))
            else:
                monkeypatch.setenv(source, proxy_url)
            reader, writer = await open_public_tcp(HOST)
            assert await reader.readexactly(len(payload)) == payload
            writer.write(payload)
            await writer.drain()
            assert await reader.read() == b""
            writer.close()
            await writer.wait_closed()
        assert seen[0].startswith(f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n".encode())
        token = base64.b64encode(b"user:p@ss")
        assert b"Proxy-Authorization: Basic " + token + b"\r\n" in seen[0]
        assert seen[1] == payload
    asyncio.run(scenario())


@pytest.mark.parametrize("scheme", ["socks5", "socks5h", "socks4", "socks4a"])
def test_socks_proxy_matches_curl_local_or_remote_dns_modes(monkeypatch, scheme):
    async def scenario():
        _public_dns(monkeypatch)
        completed = asyncio.Event()
        async def proxy(reader, writer):
            try:
                if scheme.startswith("socks4"):
                    expected = b"\x00\x00\x00\x01" if scheme == "socks4a" else socket.inet_aton(IP)
                    assert await reader.readexactly(8) == b"\x04\x01\x01\xbb" + expected
                    assert await reader.readuntil(b"\x00") == b"user\x00"
                    if scheme == "socks4a":
                        assert await reader.readuntil(b"\x00") == HOST.encode() + b"\x00"
                    writer.write(b"\x00\x5a\x00\x00\x00\x00\x00\x00")
                else:
                    assert await reader.readexactly(4) == b"\x05\x02\x00\x02"
                    writer.write(b"\x05\x02")
                    await writer.drain()
                    assert await reader.readexactly(11) == b"\x01\x04user\x04pass"
                    writer.write(b"\x01\x00")
                    await writer.drain()
                    if scheme == "socks5h":
                        expected = b"\x05\x01\x00\x03" + bytes([len(HOST)]) + HOST.encode() + b"\x01\xbb"
                    else:
                        expected = b"\x05\x01\x00\x01" + socket.inet_aton(IP) + b"\x01\xbb"
                    assert await reader.readexactly(len(expected)) == expected
                    writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                writer.write(b"connected")
                await writer.drain()
                completed.set()
            finally:
                writer.close()
        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            monkeypatch.setenv("https_proxy", f"{scheme}://user:pass@127.0.0.1:{server.sockets[0].getsockname()[1]}")
            reader, writer = await open_public_tcp(HOST)
            assert await reader.readexactly(9) == b"connected"
            await asyncio.wait_for(completed.wait(), 1)
            writer.close()
            await writer.wait_closed()
    asyncio.run(scenario())


@pytest.mark.parametrize("reply", [b"HTTP/1.1 407 secret-password\r\n\r\n",
                                  b"HTTP/1.1 502 Bad Gateway\r\n\r\n",
                                  b"bad response\r\n\r\n", b"HTTP/1.1 200"])
def test_failed_proxy_is_not_bypassed_and_socket_is_closed(monkeypatch, reply):
    async def scenario():
        _public_dns(monkeypatch)
        closed = asyncio.Event()
        async def proxy(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(reply)
                await writer.drain()
                if not reply.endswith(b"\r\n\r\n"):
                    writer.write_eof()
                assert await reader.read() == b""
                closed.set()
            finally:
                writer.close()
        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{port}")
            original = asyncio.open_connection
            async def dial(host, port, **kwargs):
                assert host == "127.0.0.1", "must not fall back to direct destination TCP"
                return await original(host, port, **kwargs)
            monkeypatch.setattr(asyncio, "open_connection", dial)
            with pytest.raises(EgressUnavailable) as error:
                await open_public_tcp(HOST)
            assert "secret-password" not in str(error.value)
            await asyncio.wait_for(closed.wait(), 1)
    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_or_cancel_during_handshake_closes_proxy(monkeypatch, cancel):
    async def scenario():
        accepted, closed = asyncio.Event(), asyncio.Event()
        async def proxy(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                accepted.set()
                assert await reader.read() == b""
                closed.set()
            finally:
                writer.close()
        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
            task = asyncio.create_task(CurlHttpTransport().open_tcp_tunnel(
                url=f"https://{HOST}", address=IP, family=socket.AF_INET,
                connect_timeout=2 if cancel else .05,
            ))
            await asyncio.wait_for(accepted.wait(), 1)
            if cancel:
                task.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
                await task
            await asyncio.wait_for(closed.wait(), 1)
    asyncio.run(scenario())


@pytest.mark.parametrize("addresses", [("127.0.0.1",), (IP, "10.0.0.1"), ("::1",),
                                      ("::ffff:93.184.216.34",), ("169.254.169.254",)])
def test_private_or_mixed_dns_never_reaches_proxy(monkeypatch, addresses):
    async def scenario():
        _public_dns(monkeypatch, addresses)
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:9999")
        async def unexpected(*args, **kwargs):
            pytest.fail("destination validation must precede proxy negotiation")
        monkeypatch.setattr(asyncio, "open_connection", unexpected)
        with pytest.raises(PermissionError):
            await open_public_tcp(HOST)
    asyncio.run(scenario())


def test_proxy_precedence_and_no_proxy_direct_route(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://upper:1234")
    monkeypatch.setenv("https_proxy", "http://lower:1234")
    monkeypatch.setenv("ALL_PROXY", "socks5://all:1234")
    assert CurlHttpTransport._tunnel_proxy_url(f"https://{HOST}") == "http://lower:1234"
    monkeypatch.setenv("NO_PROXY", ".example.test")
    assert CurlHttpTransport._tunnel_proxy_url(f"https://{HOST}") == ""
    monkeypatch.setenv("no_proxy", ".other.test")
    assert CurlHttpTransport._tunnel_proxy_url(f"https://{HOST}") == "http://lower:1234"
    monkeypatch.setenv("no_proxy", "*")
    async def scenario():
        _public_dns(monkeypatch)
        calls = []
        async def dial(host, port, **kwargs):
            calls.append((host, port, kwargs))
            return "reader", "writer"
        monkeypatch.setattr(asyncio, "open_connection", dial)
        assert await open_public_tcp(HOST) == ("reader", "writer")
        assert calls == [(IP, 443, {"family": socket.AF_INET})]
    asyncio.run(scenario())


@pytest.mark.parametrize("host,rule,expected", [("a.example.com", ".example.com", True),
    ("notexample.com", "example.com", False), ("93.184.216.34", "93.184.216.0/24", True),
    ("a.example.com", "other.test", False)])
def test_no_proxy_matching(monkeypatch, host, rule, expected):
    monkeypatch.setenv("no_proxy", rule)
    assert _bypasses_proxy(host) is expected


def test_no_proxy_case_precedence_in_case_sensitive_environments(monkeypatch):
    # Windows merges environment key casing; use a plain mapping to also cover
    # the two distinct variables that can exist on Linux/macOS.
    env = dict(os.environ)
    env.update(NO_PROXY=".example.test", no_proxy="")
    monkeypatch.setattr(os, "environ", env)
    assert _bypasses_proxy(HOST)
    env["no_proxy"] = ".other.test"
    assert not _bypasses_proxy(HOST)
