import datetime
import ipaddress
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from src.providers.curl_transport import CurlHttpTransport
from scripts.windows_update.manifest import digest
from scripts.windows_update.source import ReleaseSource
from tests.test_windows_package_update import distribution


def test_https_manifest_and_binary_staging(distribution, tmp_path, monkeypatch):
    _, local, _ = distribution
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local acceptance")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(days=1))
            .not_valid_after(now+datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    crt, pem = tmp_path / "test-ca.pem", tmp_path / "test-key.pem"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    handler = partial(SimpleHTTPRequestHandler, directory=str(Path(local.location).parent))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(crt, pem)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    original_request = CurlHttpTransport.request
    def with_local_ca(self, **kwargs):
        return original_request(self, **kwargs, ca_file=str(crt), revocation_best_effort=True)
    monkeypatch.setattr(CurlHttpTransport, "request", with_local_ca)
    try:
        online = ReleaseSource(f"https://127.0.0.1:{server.server_port}/latest.json")
        _, release = online.load()
        blob = release["files"]["AgentPark.exe"]
        cache = tmp_path / "cache"
        cache.mkdir()
        online.download(blob, cache)
        assert digest(cache / blob["sha256"]) == blob["sha256"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
