import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import socket
import ssl
from types import SimpleNamespace

import pytest
import uvicorn
from websockets.protocol import State

from src.peer_network.contracts import NetworkSettings, PeerGrant
from src.peer_network.enrollment import DeviceAdmissions
from src.peer_network.egress import EgressUnavailable, open_public_tcp
from src.peer_network.egress_contract import HttpsEgressRoute
from src.peer_network.egress_origin import EgressRetry, RoutedAttempt, egress_origin_scope, overload_trigger
from src.peer_network.service import PeerNetworkService
from src.peer_network.pairing import PairBook, PairDevice
from src.peer_network.signaling import create_signaling_app
from src.peer_network.store import PeerStore
from src.providers.curl_transport import CurlHttpTransport, CurlTransportError
from src.providers.openai_egress_retry import retry_openai_egress
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError


HOST = "model.example.test"


def _tls_server(tmp_path, hostname=HOST):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    from ipaddress import ip_address

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ip_address(hostname)) if hostname == "127.0.0.1" else x509.DNSName(hostname),
            ]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    pem, private = tmp_path / "upstream.pem", tmp_path / "upstream-key.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, private)
    return context, str(pem)


@asynccontextmanager
async def _coordinator(a, b):
    admissions = DeviceAdmissions()
    pairs = PairBook(None)
    pairs.admin(a.identity.peer_id, b.identity.peer_id, True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_signaling_app(admissions=admissions, pairs=pairs), log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            for service, name in ((a, "A"), (b, "B")):
                peer = service.identity.peer_id
                admissions.request(peer, name, "127.0.0.1")
                service.remote.provider = lambda peer=peer, name=name: [
                    {"worker_id": f"runtime:{peer}", "display_name": name, "host_kind": "runtime",
                     "workspace_path": ".", "capabilities": [], "online": True},
                ]
                await service.configure(NetworkSettings(
                    enabled=True, signaling_url=f"ws://127.0.0.1:{port}/connect", display_name=name,
                ))
            async with asyncio.timeout(10):
                while not (a.egress.allows_cloud_peer(b.identity.peer_id) and
                           b.egress.allows_cloud_peer(a.identity.peer_id)):
                    await asyncio.sleep(.01)
            yield
        finally:
            await asyncio.gather(a.stop(), b.stop())
            server.should_exit = True
            await task


@pytest.mark.parametrize("initial_failure", [503, 35])
@pytest.mark.parametrize("use_proxy", [False, True])
def test_two_devices_relay_original_tls_after_failure(tmp_path, monkeypatch, initial_failure, use_proxy):
    pytest.importorskip("aiortc")
    config, ca_file = _tls_server(tmp_path)
    payload = b"input:" + b"x" * (700 * 1024)
    response_body = b"result:" + b"y" * (700 * 1024)
    received, greetings, sni, connects = [], [], [], []

    def observe_sni(_socket, hostname, _context):
        sni.append(hostname)

    config.set_servername_callback(observe_sni)

    async def upstream(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")
                          if line.lower().startswith(b"content-length:"))
            received.append((head, await reader.readexactly(length)))
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                         + str(len(response_body)).encode() + b"\r\n\r\n" + response_body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def proxy_upstream(reader, writer, upstream_port):
        if use_proxy:
            connects.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        remote_reader, remote_writer = await asyncio.open_connection("127.0.0.1", upstream_port)
        try:
            first = await reader.readexactly(5)
            greetings.append(first)
            remote_writer.write(first)
            async def copy(src, dest):
                while chunk := await src.read(65536):
                    dest.write(chunk)
                    await dest.drain()
                if dest.can_write_eof():
                    dest.write_eof()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(copy(reader, remote_writer))
                tasks.create_task(copy(remote_reader, writer))
        finally:
            for socket in (writer, remote_writer):
                socket.close()

    async def scenario():
        async def unrelated_rpc(_grant, _call):
            return {"ok": True}
        a = PeerNetworkService(tmp_path / "a", unrelated_rpc)
        b = PeerNetworkService(tmp_path / "b", unrelated_rpc)
        async with await asyncio.start_server(upstream, "127.0.0.1", 0, ssl=config) as endpoint:
            endpoint_port = endpoint.sockets[0].getsockname()[1]
            async with await asyncio.start_server(
                lambda reader, writer: proxy_upstream(reader, writer, endpoint_port), "127.0.0.1", 0,
            ) as tap:
                async def test_dial(host):
                    assert host == HOST
                    return await asyncio.open_connection("127.0.0.1", tap.sockets[0].getsockname()[1])
                if use_proxy:
                    loop = asyncio.get_running_loop()
                    original_dns = loop.getaddrinfo
                    async def checked_dns(host, *args, **kwargs):
                        if host == HOST + ".":
                            return [(socket.AF_INET, 1, 6, "", ("93.184.216.34", 443))]
                        return await original_dns(host, *args, **kwargs)
                    monkeypatch.setattr(loop, "getaddrinfo", checked_dns)
                    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{tap.sockets[0].getsockname()[1]}")
                    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
                else:
                    monkeypatch.setattr("src.peer_network.egress.open_public_tcp", test_dial)
                async with _coordinator(a, b):
                    assert not a.store.grants and not b.store.grants
                    assert not a.connections.links and not b.connections.links
                    [target] = a.egress.candidates()
                    assert target.peer_id == b.identity.peer_id and target.name == "B"
                    attempted = asyncio.Event()

                    def origin():
                        url = f"https://{HOST}/v1/responses"
                        with egress_origin_scope(a, "default/Agent21"):
                            retry = EgressRetry()
                            def send():
                                a.event_loop.call_soon_threadsafe(attempted.set)
                                response = CurlHttpTransport().request(
                                    url=url, method="POST", body=payload, ca_file=ca_file,
                                    headers={"Authorization": "Bearer probe-only", "Expect": ""}, timeout_sec=12,
                                )
                                return {"status": response.status_code, "body": response.content}
                            error = OpenAIHttpError(503, "upstream overloaded")
                            if initial_failure == 35:
                                error = OpenAITransportError("TLS handshake failed")
                                error.__cause__ = CurlTransportError("TLS handshake failed", curl_exit_code=35)
                            result = retry_openai_egress(
                                retry, url, error,
                                safe=True, execute=send, cancel_source=None,
                            )
                            assert retry_openai_egress(
                                retry, url, OpenAIHttpError(503, "upstream overloaded"),
                                safe=True, execute=send, cancel_source=None,
                            ) is None
                            return result

                    task = asyncio.create_task(asyncio.to_thread(origin))
                    await asyncio.wait_for(attempted.wait(), 10)
                    assert a.egress.load().outbound == 1
                    assert b.egress.load().inbound == 1
                    result = await asyncio.wait_for(task, 18)
                    assert result == {"status": 200, "body": response_body}
                    events = a.egress_journal.recent()
                    assert [(item["target_name"], item["outcome"]) for item in reversed(events)] == [
                        ("B", "completed"), (None, "already_attempted"),
                    ]
                    assert events[-1]["at"] and events[-1]["finished_at"]
                    assert events[-1]["source"] == "default/Agent21"
                    assert "probe-only" not in json.dumps(events)
                    load = await a.egress.load_from(b.identity.peer_id)
                    assert load.device_name == "B"
                    await b.configure(NetworkSettings(enabled=False))
                    with pytest.raises(EgressUnavailable):
                        await a.egress.open(b.identity.peer_id, HOST)

    asyncio.run(scenario())
    assert sni == [HOST]
    assert greetings and greetings[0].startswith(b"\x16\x03")
    assert len(received) == 1 and received[0][1] == payload
    assert b"Host: model.example.test\r\n" in received[0][0]
    assert b"Authorization: Bearer probe-only\r\n" in received[0][0]
    if use_proxy:
        assert connects == [f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n".encode()]


def test_private_dns_destination_is_rejected_before_tcp(monkeypatch):
    async def scenario():
        async def answer(*args, **kwargs):
            return [(2, 1, 6, "", ("127.0.0.1", 443))]
        async def unexpected(*args, **kwargs):
            pytest.fail("egress reached a private address")
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", answer)
        monkeypatch.setattr(asyncio, "open_connection", unexpected)
        with pytest.raises(PermissionError):
            await open_public_tcp(HOST)
    asyncio.run(scenario())


@pytest.mark.parametrize("trusted", [True, False])
def test_https_proxy_certificate_validation(tmp_path, monkeypatch, trusted):
    config, ca_file = _tls_server(tmp_path, hostname="127.0.0.1")
    client_tls = ssl.create_default_context(cafile=ca_file if trusted else None)
    # Only the test proxy's CA is added to the test's client context.
    monkeypatch.setattr("src.providers.curl_tunnel.ssl.create_default_context", lambda: client_tls)
    async def scenario():
        seen = []
        async def proxy(reader, writer):
            try:
                seen.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"HTTP/1.1 200 OK\r\n\r\nopaque")
                await writer.drain()
                await reader.read()
            finally:
                writer.close()
        async with await asyncio.start_server(proxy, "127.0.0.1", 0, ssl=config) as server:
            monkeypatch.setenv("https_proxy", f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}")
            monkeypatch.setenv("no_proxy", "")
            async def connect():
                return await CurlHttpTransport().open_tcp_tunnel(
                    url=f"https://{HOST}", address="93.184.216.34", family=socket.AF_INET, connect_timeout=2,
                )
            if not trusted:
                with pytest.raises(ssl.SSLCertVerificationError):
                    await connect()
                assert not seen
                return
            reader, writer = await connect()
            assert not writer.can_write_eof()
            assert await reader.readexactly(6) == b"opaque"
            writer.close()
            await writer.wait_closed()
            assert seen == [f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n".encode()]
    asyncio.run(scenario())


@pytest.mark.parametrize("hostname", [HOST, "wrong.example.test"])
def test_origin_certificate_validation_is_preserved(tmp_path, hostname):
    config, ca_file = _tls_server(tmp_path, hostname=hostname)
    async def scenario():
        received = []
        async def upstream(reader, writer):
            try:
                received.append(await reader.read(1024))
            finally:
                writer.close()
        async with await asyncio.start_server(upstream, "127.0.0.1", 0, ssl=config) as endpoint:
            route = HttpsEgressRoute(HOST, endpoint.sockets[0].getsockname()[1])
            def send():
                with RoutedAttempt(None, None, route, "certificate-test").activate():
                    # A matching self-signed cert is untrusted; a trusted cert
                    # with another hostname must fail hostname verification.
                    with pytest.raises(CurlTransportError):
                        CurlHttpTransport().request(url=f"https://{HOST}/", timeout_sec=2,
                            ca_file=ca_file if hostname != HOST else None)
            await asyncio.to_thread(send)
            assert not any(received)
    asyncio.run(scenario())


def test_gateway_candidates_exclude_standalone_execution_workers(tmp_path):
    service = PeerNetworkService(tmp_path, None)
    service.store.settings.enabled = True
    service.socket = SimpleNamespace(state=State.OPEN)
    runtime, standalone = "a" * 64, "b" * 64
    service.cloud_pairs.devices[runtime] = PairDevice(peer_id=runtime, name="Runtime", state="linked", invitation="1" * 32)
    service.remote.receive({"kind": "remote_directory", "hosts": [
        {"peer_id": peer, "remote_workers": [
            {"worker_id": worker_id, "display_name": name, "host_kind": kind,
             "workspace_path": ".", "capabilities": [], "online": True},
        ]}
        for peer, worker_id, name, kind in (
            (runtime, f"runtime:{runtime}", "AgentPark", "runtime"),
            (standalone, standalone, "Remote Worker", "standalone"),
        )
    ]})
    assert [device.peer_id for device in service.egress.candidates()] == [runtime]


def test_saved_domain_rules_are_removed_without_losing_peer_permissions(tmp_path):
    store = PeerStore(tmp_path)
    grant = PeerGrant(peer_id="c" * 64, name="Other", read_only=True, graph_ids=["default"])
    store.grants[grant.peer_id] = grant
    store.save()
    config = tmp_path / "network.json"
    previous = json.loads(config.read_text(encoding="utf-8"))
    previous["grants"][0].update(egress_accept_hosts=["chatgpt.com"], egress_use_hosts=["example.com"])
    config.write_text(json.dumps(previous), encoding="utf-8")
    migrated = PeerStore(tmp_path)
    assert migrated.grants[grant.peer_id] == grant
    migrated.save()
    assert json.loads(config.read_text(encoding="utf-8"))["grants"] == [grant.model_dump()]


def test_overload_and_destination_contracts():
    assert overload_trigger(503) == "503"
    assert overload_trigger(0, "server_is_overloaded") == "server_is_overloaded"
    assert overload_trigger(429, "server_is_overloaded") is None
    assert overload_trigger(503, "insufficient_quota") is None
    route = HttpsEgressRoute(HOST, 8888)
    assert route.curl_args(f"https://{HOST}/v1/responses")[-1] == f"{HOST}:443:127.0.0.1:8888"
    with pytest.raises(ValueError):
        route.curl_args("https://different.example.test/v1/responses")
