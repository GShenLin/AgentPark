"""Real TLS handshakes using a temporary CA never installed in the OS."""
import asyncio
import hashlib
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from websockets.asyncio.server import serve

from src.providers.curl_transport import CurlHttpTransport, CurlTransportError
from src.peer_network import coordinator_tls
from src.peer_network.coordinator_connection import coordinator_connection


@pytest.fixture
def private_tls(tmp_path):
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Uninstalled test CA')])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .sign(ca_key, hashes.SHA256()))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost')]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    ca_file, cert_file, key_file = [tmp_path / name for name in ('ca.pem', 'server.pem', 'key.pem')]
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert_file, key_file)
    return str(ca_file), server_tls


def server_pin(ca_file):
    pem = Path(ca_file).with_name("server.pem").read_bytes()
    key = x509.load_pem_x509_certificate(pem).public_key()
    return hashlib.sha256(key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).digest()


def test_curl_accepts_supplied_ca_without_installation_and_rejects_wrong_name(private_tls):
    ca_file, server_tls = private_tls

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Length', str(len(b'portable TLS')))
            self.end_headers()
            self.wfile.write(b'portable TLS')

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.socket = server_tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = CurlHttpTransport()
    options = dict(timeout_sec=5, trust_env=False, revocation_best_effort=True)
    try:
        url = f'https://localhost:{server.server_port}/'
        with pytest.raises(CurlTransportError):
            client.request(url=url, **options)
        assert client.request(url=url, ca_file=ca_file, **options).content == b'portable TLS'
        assert client.request(url=url, pinned_spki_sha256=server_pin(ca_file), follow_redirects=False, **options).content == b'portable TLS'
        with pytest.raises(CurlTransportError):
            client.request(url=url, pinned_spki_sha256=bytes(32), follow_redirects=False, **options)
        with pytest.raises(CurlTransportError):
            client.request(url=f'https://127.0.0.1:{server.server_port}/', ca_file=ca_file, **options)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_wss_uses_private_ca_without_system_roots(private_tls, monkeypatch):
    ca_file, server_tls = private_tls
    monkeypatch.setattr('src.peer_network.coordinator_connection.get_proxy', lambda uri: None)

    async def scenario():
        async def handler(ws):
            await ws.send('portable WSS')

        async with serve(handler, '127.0.0.1', 0, ssl=server_tls) as server:
            port = server.sockets[0].getsockname()[1]
            tls = ssl.create_default_context(cafile=ca_file)
            async with coordinator_connection(f'wss://localhost:{port}', tls=tls) as ws:
                assert await ws.recv() == 'portable WSS'
            with pytest.raises(ssl.SSLCertVerificationError):
                async with coordinator_connection(f'wss://127.0.0.1:{port}', tls=tls):
                    pytest.fail('wrong server identity accepted')

    asyncio.run(scenario())

def test_wss_pin_checked_before_http_upgrade(private_tls, monkeypatch, tmp_path):
    ca_file, server_tls = private_tls
    monkeypatch.setattr('src.peer_network.coordinator_connection.get_proxy', lambda uri: None)
    monkeypatch.setattr(coordinator_tls, '_get_runtime_root', lambda: str(tmp_path))
    config = tmp_path / 'config'
    config.mkdir()

    def configure_pin(pin):
        (config / 'coordinator-pin.local.json').write_text(json.dumps({
            'server_ip': '127.0.0.1', 'spki_sha256': pin.hex(),
        }), encoding='utf-8')

    requests = []

    async def handler(ws):
        await ws.send("ready")

    async def scenario():
        async with serve(handler, '127.0.0.1', 0, ssl=server_tls,
                         process_request=lambda ws, request: requests.append(request)) as server:
            port = server.sockets[0].getsockname()[1]
            url = f'wss://127.0.0.1:{port}/connect'
            monkeypatch.setattr(coordinator_tls, 'COORDINATOR_PORT', port)
            configure_pin(bytes(32))
            with pytest.raises(ssl.SSLCertVerificationError, match="public key mismatch"):
                async with coordinator_connection(url):
                    pytest.fail("wrong public key accepted")
            assert not requests
            configure_pin(server_pin(ca_file))
            async with coordinator_connection(url) as ws:
                assert await ws.recv() == "ready"
            assert len(requests) == 1

    asyncio.run(scenario())
