import json
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from nodes.acp_agent_node import Node
from src.harness import install_manager
from src.harness.acp_targets import TARGETS, parse_config
from src.harness.adapters import acp_agent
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
    monkeypatch.setattr(install_manager, 'get_workspace_root', lambda: str(tmp_path))
    monkeypatch.setenv('PATH', '')
    monkeypatch.setattr(install_manager, 'find_node_runtime', lambda: pytest.fail('external cli should not probe node'))
    monkeypatch.setattr(install_manager, 'file_lease', lambda *_, **__: pytest.fail('external cli should not lock'))
    monkeypatch.setattr(install_manager, 'check_updates', lambda *_, **__: pytest.fail('external cli should not check npm updates'))

    assert descriptor('kit') not in INSTALLATIONS
    assert descriptor('kit').installation in UNMANAGED_INSTALLATIONS
    assert install_manager.managed_argv('kit') is None
    assert install_manager.resolve_command('kit') == 'kit'
    assert install_manager.check_installation('kit')['status'] == 'missing'
    with pytest.raises(install_manager.HarnessExecutableNotFound):
        install_manager.command_argv('kit')

    jobs = HarnessJobs()
    for action in ('install', 'upgrade', 'uninstall', 'prepare_runtime'):
        for method in (jobs.start, install_manager.mutate_installation):
            with pytest.raises(ValueError, match='managed outside AgentPark'):
                method('kit', action)
    assert not jobs.list()

    # Use an existing executable that supports --version on every platform.
    monkeypatch.setattr(install_manager.shutil, 'which', lambda name: sys.executable if name == 'kit' else None)
    status = install_manager.check_installation('kit', include_updates=True)
    assert status['status'] == 'ready' and status['source'] == 'external'
    assert status['executable_path'] == sys.executable and status['version']
    assert not status['can_upgrade'] and not status['can_uninstall'] and not status['needs_node_runtime']
    request = SimpleNamespace(acp_config=('kit', {}), approval_mode='interactive', graph_id='default')
    context = SimpleNamespace(values={'_leased_installation': 'kit'})
    argv, _ = acp_agent.Adapter().launch_config(request, context)
    assert argv == [sys.executable, 'acp']

    # Failing --version must surface as an explicit error instead of silent fallback.
    monkeypatch.setattr(install_manager, 'run_process', lambda *_, **__: '')
    failed = install_manager.check_installation('kit')
    assert failed['status'] == 'error' and 'no version' in failed['error']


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
