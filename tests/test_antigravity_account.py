import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.harness import antigravity_account as account
from src.harness.antigravity_vault import Credential, NATIVE_TARGET, NativeVault
from src.web_backend.provider_auth_api import ProviderAuthApiDomain


@pytest.fixture
def host(monkeypatch):
    records = {}

    class Missing(Exception):
        winerror = 1168

    def read(name, kind):
        if name not in records:
            raise Missing
        return records[name]

    keyring = SimpleNamespace(CRED_TYPE_GENERIC=1, CredRead=read,
        CredDelete=lambda name, kind: records.pop(name),
        CredEnumerate=lambda pattern, flags: [r for k, r in records.items() if k.startswith(pattern[:-1])])
    monkeypatch.setitem(sys.modules, 'win32cred', keyring)
    monkeypatch.setitem(sys.modules, 'pywintypes', SimpleNamespace(error=Missing))

    def write(target, credential):
        records[target] = dict(TargetName=target, UserName=credential.username, Persist=credential.persist,
                               CredentialBlob=credential.blob)

    monkeypatch.setattr(NativeVault, 'write', staticmethod(write))
    native = account.NativeAccount()
    monkeypatch.setattr(native, '_require_windows', lambda: None)

    def login(email, token):
        records[NATIVE_TARGET] = dict(TargetName=NATIVE_TARGET, UserName='local', Persist=2,
            CredentialBlob=json.dumps({'token': {'refresh_token': token}, 'id_token_email': email}).encode())

    return native, records, login


@pytest.mark.skipif(sys.platform != 'win32', reason='Requires Windows Credential Manager')
def test_real_vault_preserves_native_blob():
    import win32cred

    target = f'AgentParkTest:Antigravity:{uuid4()}'
    blob = '{"token":{"sample":"测试"},"id_token_email":"test@example.invalid"}'.encode()
    credential = Credential('test@example.invalid', blob, '测试', win32cred.CRED_PERSIST_SESSION)
    NativeVault.write(target, credential)
    try:
        assert NativeVault.read(target) == credential
    finally:
        win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC)


def test_import_sync_switch_remove(host):
    native, records, login = host
    assert not native.status()['credentialPresent']
    login('a@example.com', 'private-first')
    with pytest.raises(RuntimeError, match='Import'):
        native.save_local(allow_new=False)
    native.save_local(allow_new=True)
    first = native.status()['activeAccountId']
    login('A@example.com', 'private-new')
    native.save_local(allow_new=False)
    login('b@example.com', 'private-other')
    native.save_local(allow_new=True)
    other = native.status()['activeAccountId']
    login('b@example.com', 'private-rotated')
    native.select(first)
    assert b'private-new' in records[NATIVE_TARGET]['CredentialBlob']
    native.select(other)
    assert b'private-rotated' in records[NATIVE_TARGET]['CredentialBlob']
    assert 'private-' not in json.dumps(native.status())
    native.remove(other)
    status = native.status()
    assert status['email'] == 'b@example.com' and status['activeAccountId'] is None
    assert status['accounts'] == [{'email': 'A@example.com', 'id': first}]
    records[NATIVE_TARGET]['CredentialBlob'] = b'invalid'
    with pytest.raises(RuntimeError, match='format'):
        native.status()


@pytest.mark.parametrize('exit_code', [0, 1])
def test_login_runs_managed_cli_and_tracks_result(monkeypatch, host, exit_code):
    native, _, login = host
    monkeypatch.setattr(account, 'command_argv', lambda harness: ['managed-agy'])
    monkeypatch.setenv('AGY_LLM_GATEWAY_API_KEY', 'wrong-mode')
    monkeypatch.setattr(account.subprocess, 'CREATE_NEW_CONSOLE', 16, raising=False)
    launch = Mock()
    launch.return_value.wait.return_value = exit_code
    monkeypatch.setattr(account.subprocess, 'Popen', launch)
    thread = Mock()
    monkeypatch.setattr(account, 'Thread', thread)
    native.start_login()
    assert native.status()['loginRunning']
    with pytest.raises(RuntimeError, match='already running'):
        native.start_login()
    launch.assert_called_once()
    assert launch.call_args.args == (['managed-agy', 'acp', '--login'],)
    assert 'AGY_LLM_GATEWAY_API_KEY' not in launch.call_args.kwargs['env']
    login('new@example.com', 'private')
    args = thread.call_args.kwargs
    args['target'](*args['args'])
    status = native.status()
    assert not status['loginRunning']
    assert bool(status['loginError']) == bool(exit_code)
    assert bool(status['activeAccountId']) == (exit_code == 0)


@pytest.mark.parametrize('action', ['status', 'login', 'sync', 'import', 'select', 'remove'])
def test_remote_request_denied(action):
    domain = ProviderAuthApiDomain(SimpleNamespace())
    request = Request({'type': 'http', 'client': ('192.0.2.1', 8000), 'headers': []})
    with pytest.raises(HTTPException) as exc:
        getattr(domain, 'antigravity_account_' + action)(request)
    assert exc.value.status_code == 403
