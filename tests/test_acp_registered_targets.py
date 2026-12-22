import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from nodes.acp_agent_node import Node
from src.harness import install_manager
from src.harness.acp_targets import TARGETS, parse_config
from src.harness.adapters import acp_agent
from src.harness.external_executable import find_external_executable
from src.harness.jobs import HarnessJobs
from src.harness.registry import INSTALLATIONS, UNMANAGED_INSTALLATIONS, descriptor
from src.web_backend import harness_api
from src.web_backend.route_registry import ApiRouteRegistry


@pytest.mark.parametrize('inherited', [None, 'us-central1', 'US'])
def test_antigravity_acp_pins_cloud_location(inherited):
    env = {'GOOGLE_GENAI_USE_VERTEXAI': 'true'}
    if inherited is not None:
        env['GOOGLE_CLOUD_LOCATION'] = inherited
    TARGETS['antigravity'].configure_env(env)
    assert env['GOOGLE_CLOUD_LOCATION'] == 'US'
    assert 'GOOGLE_GENAI_USE_VERTEXAI' not in env


@pytest.mark.parametrize(('key', 'command', 'args'), [
    ('opencode', 'opencode', ('acp',)), ('qwen_code', 'qwen', ('--acp',)),
    ('kimi_cli', 'kimi', ('acp',)), ('codex_acp', 'codex-acp', ()),
    ('claude_acp', 'claude-agent-acp', ()),
    ('deepseek_harness', 'dsh', ('--profile', 'acp')),
    ('workbuddy_cli', 'codebuddy', ('--acp',)),
    ('minimax_code', 'mcode', ('acp',)), ('gemini_cli', 'gemini', ('--acp',)),
])
def test_canvas_target_resolves_managed_stdio_launch(key, command, args):
    target = TARGETS[key]
    install = descriptor(target.installation)
    assert install in INSTALLATIONS and install.executable == command
    assert target.launch_args('interactive') == target.launch_args('yolo') == args


def test_kit_uses_an_external_cli_without_package_management(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    decoy_cwd = tmp_path / 'decoy_cwd'
    rel_bin = decoy_cwd / 'relbin'
    script_bin = tmp_path / 'script_bin'
    real_bin = tmp_path / 'real_bin'
    for directory in (workspace, decoy_cwd, rel_bin, script_bin, real_bin):
        directory.mkdir(parents=True)

    # Plant decoys in CWD, workspace, relative PATH entry, and Windows shell wrappers.
    for decoy_dir in (decoy_cwd, workspace, rel_bin):
        (decoy_dir / 'kit.exe').write_bytes(b'decoy')
        (decoy_dir / 'kit.cmd').write_text('@echo decoy\r\n', encoding='utf-8')
        (decoy_dir / 'kit').write_text('#!/bin/sh\necho decoy\n', encoding='utf-8')
    (script_bin / 'kit.cmd').write_text('@echo cmd-wrapper\r\n', encoding='utf-8')
    (script_bin / 'kit.bat').write_text('@echo bat-wrapper\r\n', encoding='utf-8')
    (script_bin / 'kit.ps1').write_text('Write-Output ps1-wrapper\n', encoding='utf-8')

    monkeypatch.setattr(install_manager, 'get_workspace_root', lambda: str(workspace))
    monkeypatch.chdir(decoy_cwd)
    monkeypatch.setenv('PATH', os.pathsep.join(['', '.', 'relbin', str(script_bin)]))
    monkeypatch.setattr(install_manager, 'find_node_runtime', lambda: pytest.fail('external cli should not probe node'))
    monkeypatch.setattr(install_manager, 'file_lease', lambda *_, **__: pytest.fail('external cli should not lock'))
    monkeypatch.setattr(install_manager, 'check_updates', lambda *_, **__: pytest.fail('external cli should not check npm updates'))

    assert descriptor('kit') not in INSTALLATIONS
    assert descriptor('kit').installation in UNMANAGED_INSTALLATIONS
    assert install_manager.managed_argv('kit') is None
    # Decoys in CWD, relative PATH, and .cmd/.bat/.ps1 must never be discovered.
    assert find_external_executable('kit') is None
    assert install_manager.check_installation('kit')['status'] == 'missing'
    with pytest.raises(install_manager.HarnessExecutableNotFound):
        install_manager.resolve_command('kit')
    for override in ('kit.cmd', 'KIT', r'.\kit.cmd'):
        with pytest.raises(ValueError, match='override'):
            install_manager.resolve_command('kit', override)
    with pytest.raises(install_manager.HarnessExecutableNotFound):
        install_manager.command_argv('kit')

    jobs = HarnessJobs()
    for action in ('install', 'upgrade', 'uninstall', 'prepare_runtime'):
        for method in (jobs.start, install_manager.mutate_installation):
            with pytest.raises(ValueError, match='managed outside AgentPark'):
                method('kit', action)
    assert not jobs.list()

    # Place a real binary in an explicit absolute PATH directory after the decoys.
    real_binary = real_bin / ('kit.exe' if os.name == 'nt' else 'kit')
    real_binary.write_bytes(b'binary')
    if os.name != 'nt':
        real_binary.chmod(0o755)
    monkeypatch.setenv('PATH', os.pathsep.join(['', '.', 'relbin', str(script_bin), str(real_bin)]))

    expected_path = os.fspath(real_binary)
    assert find_external_executable('kit') == expected_path
    assert install_manager.resolve_command('kit') == expected_path
    assert install_manager.resolve_command('kit', 'kit') == expected_path
    assert install_manager.command_argv('kit') == [expected_path]

    probed = []
    monkeypatch.setattr(install_manager, 'run_process', lambda argv, **kwargs: probed.append((argv, kwargs)) or 'kit 0.9.0\n')
    status = install_manager.check_installation('kit', include_updates=True)
    assert probed == [([expected_path, '--version'], {'cwd': str(workspace), 'timeout': 20})]
    assert status['status'] == 'ready' and status['source'] == 'external'
    assert status['installation'] == 'external' and status['executable_path'] == expected_path
    assert status['version'] == 'kit 0.9.0'
    assert not status['can_upgrade'] and not status['can_uninstall']
    assert not status['needs_node_runtime'] and not status['can_launch_terminal'] and not status['supports_plugins']

    request = SimpleNamespace(acp_config=('kit', {}), approval_mode='interactive', graph_id='default')
    context = SimpleNamespace(values={'_leased_installation': 'kit'})
    argv, _ = acp_agent.Adapter().launch_config(request, context)
    assert argv == [expected_path, 'acp']

    # Empty output and non-zero exit must surface as explicit errors.
    monkeypatch.setattr(install_manager, 'run_process', lambda *_, **__: '')
    empty_status = install_manager.check_installation('kit')
    assert empty_status['status'] == 'error' and 'no version' in empty_status['error']

    def _fail_version(*_, **__):
        raise RuntimeError('exit code 1')

    monkeypatch.setattr(install_manager, 'run_process', _fail_version)
    failed_status = install_manager.check_installation('kit')
    assert failed_status['status'] == 'error' and 'exit code 1' in failed_status['error']

    # Real subprocess probe (unmocked run_process) with sys.executable.
    monkeypatch.undo()
    monkeypatch.setattr(install_manager, 'get_workspace_root', lambda: str(workspace))
    monkeypatch.setattr(install_manager, 'find_node_runtime', lambda: pytest.fail('external cli should not probe node'))
    monkeypatch.setattr(install_manager, 'file_lease', lambda *_, **__: pytest.fail('external cli should not lock'))
    monkeypatch.setattr(install_manager, 'find_external_executable', lambda name: sys.executable if name == 'kit' else None)
    real_status = install_manager.check_installation('kit')
    assert real_status['status'] == 'ready' and 'Python' in real_status['version']


def test_find_external_executable_validates_names_and_posix_rules(tmp_path, monkeypatch):
    for bad in ('', ' kit', 'dir/kit', r'dir\kit', '..', 'C:kit'):
        with pytest.raises(ValueError):
            find_external_executable(bad, path_env='', windows=True)

    posix_bin = tmp_path / 'bin'
    posix_bin.mkdir()
    tool = posix_bin / 'kit'
    tool.write_text('#!/bin/sh\n', encoding='utf-8')

    # Reject relative PATH entries, including leading-space relative entries like " /bin".
    assert find_external_executable('kit', path_env='.:relbin:', windows=False) is None
    if os.name != 'nt':
        # Leading space makes a PATH entry relative on POSIX and must not be stripped.
        assert find_external_executable('kit', path_env=f' {posix_bin}', windows=False) is None
        # Legitimate trailing-space directory names must be preserved verbatim.
        spaced_dir = tmp_path / 'dir '
        spaced_dir.mkdir()
        spaced_tool = spaced_dir / 'kit'
        spaced_tool.write_text('#!/bin/sh\n', encoding='utf-8')
        spaced_tool.chmod(0o755)
        assert find_external_executable('kit', path_env=str(spaced_dir), windows=False) == os.fspath(spaced_tool)

        # Symlink + ".." must not be lexically collapsed via abspath/normpath.
        real_root = tmp_path / 'opt' / 'real'
        real_bin = real_root / 'bin'
        real_bin.mkdir(parents=True)
        real_kit = real_root / 'kit'
        real_kit.write_text('#!/bin/sh\n', encoding='utf-8')
        real_kit.chmod(0o755)
        tools_dir = tmp_path / 'tools'
        tools_dir.mkdir()
        (tools_dir / 'current').symlink_to(real_bin)
        sym_parent = f'{tools_dir}/current/..'
        assert find_external_executable('kit', path_env=sym_parent, windows=False) == f'{sym_parent}/kit'

        tool.chmod(0o644)
        assert find_external_executable('kit', path_env=str(posix_bin), windows=False) is None
        tool.chmod(0o755)
        assert find_external_executable('kit', path_env=str(posix_bin), windows=False) == os.fspath(tool)
    else:
        monkeypatch.chdir(tmp_path)
        posix_entry = '/' + posix_bin.relative_to(posix_bin.anchor).as_posix()
        # Leading space turns a POSIX entry into a relative path and must be rejected.
        monkeypatch.setattr('src.harness.external_executable.os.access', lambda *_: True)
        assert find_external_executable('kit', path_env=f' {posix_entry}', windows=False) is None
        monkeypatch.setattr('src.harness.external_executable.os.access', lambda *_: False)
        assert find_external_executable('kit', path_env=f'.:{posix_entry}', windows=False) is None
        monkeypatch.setattr('src.harness.external_executable.os.access', lambda *_: True)
        assert find_external_executable('kit', path_env=f'.:{posix_entry}', windows=False) == os.fspath(Path(posix_entry) / 'kit')

        # Simulate POSIX trailing-space directory and symlink + ".." without lexical normpath collapse.
        class _FakePosixPath:
            def __init__(self, raw):
                self._raw = str(raw)

            def __truediv__(self, other):
                return _FakePosixPath(f'{self._raw}/{other}')

            def is_dir(self):
                return self._raw in {'/spaced ', '/tools/current/..'}

            def is_file(self):
                return self._raw in {'/spaced /kit', '/tools/current/../kit'}

            def __fspath__(self):
                return self._raw

        monkeypatch.setattr('src.harness.external_executable.Path', _FakePosixPath)
        assert find_external_executable('kit', path_env='/spaced ', windows=False) == '/spaced /kit'
        assert find_external_executable('kit', path_env=' /spaced ', windows=False) is None
        assert find_external_executable('kit', path_env='/tools/current/..', windows=False) == '/tools/current/../kit'


def test_kit_web_api_contract_and_broker_unmanaged_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(install_manager, 'get_workspace_root', lambda: str(tmp_path))
    monkeypatch.setattr(install_manager, 'find_external_executable', lambda name: sys.executable if name == 'kit' else None)
    real_check = install_manager.check_installation
    monkeypatch.setattr(
        harness_api,
        'check_installation',
        lambda hid, include_updates=False: (
            real_check(hid, include_updates=include_updates)
            if hid == 'kit'
            else {'id': hid, 'status': 'missing'}
        ),
    )
    core = SimpleNamespace(access_api=SimpleNamespace(require_developer=lambda _: None))
    domain = harness_api.HarnessApiDomain(core)
    app = FastAPI()
    app.get('/harnesses')(domain.list_harnesses)
    app.get('/harnesses/{harness_id}')(domain.check_harness)
    app.post('/harnesses/{harness_id}/operations')(domain.operate_harness)

    with TestClient(app, client=('127.0.0.1', 8000)) as owner:
        listing = owner.get('/harnesses')
        assert listing.status_code == 200
        assert all(item['id'] != 'kit' for item in listing.json()['harnesses'])
        detail = owner.get('/harnesses/kit')
        assert detail.status_code == 200
        body = detail.json()
        assert body['installation'] == 'external' and body['source'] == 'external'
        assert body['can_launch_terminal'] is False and body['supports_plugins'] is False
        op = owner.post('/harnesses/kit/operations', json={'action': 'install'})
        assert op.status_code == 400 and 'managed outside AgentPark' in op.text

    # Broker metadata must omit installation lock paths for external runtimes.
    captured = {}

    class _FakeBroker:
        def inspect(self, **kwargs):
            return None

    class _FakeClient:
        broker_process_id = 'proc-1'
        writer_generation = 1

        def request(self, method, params=None):
            if method == 'initialize':
                return {'protocolVersion': 1, 'agentCapabilities': {}}
            return {'sessionId': 's-1', 'configOptions': []}

    def _fake_open_broker(broker, **kwargs):
        captured.update(kwargs)
        return _FakeClient()

    monkeypatch.setattr(acp_agent, 'get_workspace_process_broker', lambda: _FakeBroker())
    monkeypatch.setattr(acp_agent.AcpClient, 'open_broker', staticmethod(_fake_open_broker))
    adapter = acp_agent.Adapter()
    adapter._pending_context = SimpleNamespace(node_directory=str(tmp_path), values={})
    adapter._pending_signature = None
    req = SimpleNamespace(
        cwd=str(tmp_path),
        state_dir=tmp_path / 'state',
        graph_id='default',
        node_instance_id='kit-node',
        session_id='default',
        cancel_source=None,
        remote_enabled=False,
    )
    req.state_dir.mkdir()
    adapter.open(req, [sys.executable, 'acp'], {}, ('kit', {}), SimpleNamespace(emit=lambda *a, **k: None))
    assert captured['metadata']['installations'] == ['kit']
    assert captured['metadata']['installation_lock_paths'] == []


def test_canvas_requires_explicit_target_instead_of_publishing_static_options():
    field = Node.config_schema['acp_config']
    assert 'options' not in field
    assert field['default'] == {'target': '', 'selections': {}}
    with pytest.raises(ValueError, match='Select an installed ACP target'):
        parse_config(field['default'])


def test_acp_targets_uses_local_installation_status_and_requires_developer(monkeypatch):
    calls = []
    statuses = {'deepseek_harness': 'ready', 'qwen_code': 'busy', 'kimi_cli': 'error'}

    def check(key, *, include_updates=False):
        assert not include_updates
        calls.append(key)
        return {'status': statuses.get(key, 'missing'), 'error': 'bad launcher' if key == 'kimi_cli' else ''}

    def require_developer(request):
        if request.headers.get('role') != 'developer':
            raise HTTPException(403)

    monkeypatch.setattr(harness_api, 'check_installation', check)
    core = SimpleNamespace(access_api=SimpleNamespace(require_developer=require_developer))
    core.harness_api = harness_api.HarnessApiDomain(core)
    app = FastAPI()
    method, path, resolve = next(route for route in ApiRouteRegistry.ROUTES if route[1] == '/api/acp/targets')
    app.add_api_route(path, resolve(core), methods=[method.upper()])
    with TestClient(app) as client:
        assert client.get(path).status_code == 403
        assert not calls
        response = client.get(path, headers={'role': 'developer'})
    assert response.status_code == 200
    assert sorted(calls) == sorted(TARGETS)
    assert response.json()['targets'] == [
        {'value': key, 'label': TARGETS[key].label, 'status': status,
         'error': 'bad launcher' if key == 'kimi_cli' else ''}
        for key, status in statuses.items()
    ]


def test_target_installation_check_reports_exclusive_lease_as_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(install_manager, 'get_workspace_root', lambda: str(tmp_path))
    installation = 'deepseek_harness'
    path = install_manager.install_root(installation).parent / f'{installation}.lock'
    with install_manager.file_lease(path, exclusive=True):
        status = install_manager.check_installation(installation)
    assert status['status'] == 'busy'
    assert 'busy' in status['error']


@pytest.mark.parametrize(('capabilities', 'expected'), [
    ({'loadSession': True, 'sessionCapabilities': {'resume': {}}}, 'session/resume'),
    ({'loadSession': True}, 'session/load'), ({}, None),
])
def test_restore_uses_negotiated_method_only(tmp_path, monkeypatch, capabilities, expected):
    cwd = str(tmp_path)
    state = tmp_path / 'session.json'
    state.write_text(json.dumps({'session_id': 'saved', 'cwd': cwd}), encoding='utf-8')
    calls = []

    class Client:
        def __init__(self, argv, *, on_update, **kwargs):
            self.on_update = on_update

        def request(self, method, params):
            if method == 'initialize':
                return {'protocolVersion': 1, 'agentCapabilities': capabilities}
            calls.append(method)
            assert params['sessionId'] == 'saved'
            if method == 'session/load':
                self.on_update({'sessionId': 'saved', 'update': {'sessionUpdate': 'archived'}})
            return {'configOptions': []}

    monkeypatch.setattr(acp_agent, 'AcpClient', Client)
    adapter = acp_agent.Adapter()
    request = SimpleNamespace(state_dir=tmp_path, cwd=cwd, cancel_source=None)
    if expected:
        adapter.open(request, [], {}, ('opencode', {}), None)
        assert calls == [expected] and adapter.session_id == 'saved'
    else:
        with pytest.raises(RuntimeError, match='cannot restore'):
            adapter.open(request, [], {}, ('opencode', {}), None)
        assert not calls
