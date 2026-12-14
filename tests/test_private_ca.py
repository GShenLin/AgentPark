"""Security boundaries of the offline root and the single-IP online issuer."""
import importlib.util
import ipaddress
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes

DEPLOYMENT = Path(__file__).parents[1] / 'deploy' / 'peer-network'
SERVER_IP = ipaddress.IPv4Address('203.0.113.10')
OTHER_IP = ipaddress.IPv4Address('198.51.100.20')

spec = importlib.util.spec_from_file_location('deployment_private_ca', DEPLOYMENT / 'private_ca.py')
pki = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pki)


def chain(server_ip):
    root_key, issuer_key = pki.new_key(), pki.new_key()
    root = pki.create_root(root_key)
    issuer = pki.sign_issuer(pki.issuer_csr(issuer_key, server_ip=server_ip), root, root_key, server_ip=server_ip)
    return root, issuer, issuer_key


def csr(*names):
    return (x509.CertificateSigningRequestBuilder().subject_name(pki.name('test'))
            .add_extension(x509.SubjectAlternativeName(list(names)), critical=False)
            .sign(pki.new_key(), hashes.SHA256()))


@pytest.mark.parametrize('server_ip,wrong_ip', [(SERVER_IP, OTHER_IP), (OTHER_IP, SERVER_IP)])
def test_online_issuer_cannot_create_subordinate_ca_or_other_ip(server_ip, wrong_ip):
    root, issuer, key = chain(server_ip)
    assert issuer.extensions.get_extension_for_class(x509.BasicConstraints).value.path_length == 0
    constraints = issuer.extensions.get_extension_for_class(x509.NameConstraints)
    assert constraints.critical
    assert constraints.value.permitted_subtrees == [x509.IPAddress(ipaddress.IPv4Network((server_ip, 32)))]
    assert constraints.value.excluded_subtrees == [x509.DNSName('')]
    issuer.verify_directly_issued_by(root)
    for names in [(x509.IPAddress(wrong_ip),),
                  (x509.DNSName(str(server_ip)),),
                  (x509.IPAddress(server_ip), x509.DNSName('example.com')),
                  (x509.IPAddress(server_ip), x509.IPAddress(wrong_ip))]:
        with pytest.raises(ValueError, match='exactly'):
            pki.sign_server(csr(*names), issuer, key, server_ip=server_ip)


def test_configured_ip_must_match_issuer():
    root_key, issuer_key = pki.new_key(), pki.new_key()
    root = pki.create_root(root_key)
    request = pki.issuer_csr(issuer_key, server_ip=SERVER_IP)
    with pytest.raises(ValueError, match='issuer CSR'):
        pki.sign_issuer(request, root, root_key, server_ip=OTHER_IP)
    issuer = pki.sign_issuer(request, root, root_key, server_ip=SERVER_IP)
    with pytest.raises(ValueError, match='Issuing CA identity'):
        pki.sign_server(csr(x509.IPAddress(OTHER_IP)), issuer, issuer_key, server_ip=OTHER_IP)


def test_issuer_constraints_must_match_configured_ip_even_if_subject_matches():
    root_key, issuer_key = pki.new_key(), pki.new_key()
    root = pki.create_root(root_key)
    cert = pki.builder(pki.issuer_subject(SERVER_IP), issuer_key.public_key(), root.subject, 1825)
    cert = pki.ca_extensions(cert, issuer_key.public_key(), root_key.public_key(), 0)
    issuer = cert.add_extension(pki.issuer_constraints(OTHER_IP), critical=True).sign(root_key, hashes.SHA256())
    with pytest.raises(ValueError, match='constrained to the configured public IP'):
        pki.sign_server(csr(x509.IPAddress(SERVER_IP)), issuer, issuer_key, server_ip=SERVER_IP)


def test_leaf_identity_purpose_and_validity():
    _, issuer, key = chain(SERVER_IP)
    request = csr(x509.IPAddress(SERVER_IP))
    leaf = pki.sign_server(request, issuer, key, server_ip=SERVER_IP)
    leaf.verify_directly_issued_by(issuer)
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert list(leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value) == [x509.IPAddress(SERVER_IP)]
    assert list(leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]
    assert 90 <= (leaf.not_valid_after_utc - leaf.not_valid_before_utc).total_seconds() / 86400 < 91
    with pytest.raises(ValueError, match='does not match'):
        pki.sign_server(request, issuer, pki.new_key(), server_ip=SERVER_IP)


def test_install_verifies_only_configured_ip(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('deployment_tls_server', DEPLOYMENT / 'tls_server.py')
    tls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tls)
    monkeypatch.setattr(tls, 'ROOT', tmp_path)
    calls = []
    monkeypatch.setattr(tls.subprocess, 'run', lambda command, **kwargs: calls.append(command))
    root, issuer, issuer_key = chain(OTHER_IP)
    server_key = pki.new_key()
    request = (x509.CertificateSigningRequestBuilder().subject_name(pki.name('test'))
               .add_extension(x509.SubjectAlternativeName([x509.IPAddress(OTHER_IP)]), critical=False)
               .sign(server_key, hashes.SHA256()))
    leaf = pki.sign_server(request, issuer, issuer_key, server_ip=OTHER_IP)
    fullchain = leaf.public_bytes(pki.PEM) + issuer.public_bytes(pki.PEM)
    (tmp_path / 'incoming.pem').write_bytes(fullchain)
    (tmp_path / 'server-key.pem').write_bytes(pki.key_bytes(server_key))
    root_path = tmp_path / 'root.pem'
    root_path.write_bytes(root.public_bytes(pki.PEM))

    with pytest.raises(ValueError, match='exactly the configured server IP'):
        tls.install(root_path, server_ip=SERVER_IP)
    assert not calls

    tls.install(root_path, server_ip=OTHER_IP)
    assert calls[0][:8] == ['openssl', 'verify', '-CAfile', str(root_path), '-purpose', 'sslserver', '-verify_ip', str(OTHER_IP)]
    assert (tmp_path / 'fullchain.pem').read_bytes() == fullchain


@pytest.mark.parametrize('script,operation', [
    ('create_private_root.py', 'issuer.csr'),
    ('private_ca_server.py', 'prepare'),
    ('private_ca_server.py', 'renew'),
    ('tls_server.py', 'install'),
])
@pytest.mark.parametrize('options,error', [([], 'required'), (['--server-ip', '::1'], 'invalid IPv4Address')])
def test_certificate_cli_rejects_missing_or_invalid_ip(script, operation, options, error):
    result = subprocess.run([sys.executable, '-B', str(DEPLOYMENT / script), operation, *options],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert '--server-ip' in result.stderr and error in result.stderr
