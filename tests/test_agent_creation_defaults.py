import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from nodes.agent_node_contract import AGENT_CONFIG_DEFAULTS
from src.agent_creation_defaults import validate_agent_creation_defaults
from src.web_backend.settings_api import SettingsApiDomain


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.node_storage import runtime_paths
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(workspace_settings, 'get_workspace_root', lambda: str(tmp_path))
    monkeypatch.setattr(runtime_paths, '_get_runtime_root', lambda: str(tmp_path))
    monkeypatch.setattr(runtime_paths, '_get_resource_root', lambda: str(root))
    monkeypatch.setattr(runtime_paths, '_get_graphs_dir', lambda: str(tmp_path / 'memories'))
    monkeypatch.setattr('src.web_backend.default_settings_storage.default_agent_profile_warnings', lambda *a, **k: [])
    monkeypatch.setattr('src.web_backend.settings_api.default_agent_profile_warnings', lambda *a, **k: [])
    catalog = {'preferred': {'type': 'openai', 'supportmode': ['chat'], 'model': 'model-a',
                            'models': ['model-a', 'model-b'], 'features': {}}}
    monkeypatch.setattr('src.config_loader.ConfigLoader.get_provider_catalog', lambda _: catalog)
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'config.json').write_text('{}', encoding='utf-8')
    return tmp_path


def save_defaults(fields):
    return SettingsApiDomain(SimpleNamespace()).update_settings_section('defaults', {
        'content': json.dumps({'agentNode': {'minSendDelayMs': 200, 'creationDefaults': fields}}),
    })


def test_saved_defaults_reach_templates_and_new_nodes_without_changing_existing_nodes(workspace):
    from src.web_backend import create_app
    from src.node_storage.node_config_service import read_node_config_strict
    fields = {'provider_id': 'preferred', 'model': 'model-b', 'instruction': '默认提示词',
              'tools': ['file_read_tools'], 'skills': [], 'thinking': 'enabled', 'reasoning_effort': 'max'}
    saved = save_defaults(fields)
    assert saved['data']['agentNode']['creationDefaults'] == fields
    assert 'creationDefaults' not in json.loads((workspace / 'config/config.json').read_text())['agentNode']
    assert json.loads((workspace / 'config/agent-creation-defaults.local.json').read_text(encoding='utf-8')) == fields
    client = TestClient(create_app())
    response = client.get('/api/nodes/templates/agent_node')
    assert response.status_code == 200, response.text
    template = response.json()
    assert set(template['creation_default_fields']) == set(fields)
    assert all(template['fields'][key] == value for key, value in fields.items())
    assert [item['value'] for item in template['schema']['model']['options']] == ['model-a', 'model-b']
    # Preset editing starts from the built-in node contract, independently of creation defaults.
    preset = client.get('/api/nodes/templates/agent_node?for_preset=true').json()
    assert preset['fields']['instruction'] == ''
    assert 'provider_id' not in preset['fields']
    assert 'model' not in preset['fields']
    assert preset['creation_default_fields'] == []
    created = client.post('/api/nodes/instances', json={'node_id': 'First', 'type_id': 'agent_node', 'graph_id': 'test'})
    assert created.status_code == 200, created.text
    path = created.json()['config_path']
    config = read_node_config_strict(path)
    assert all(config[key] == value for key, value in fields.items())
    save_defaults({**fields, 'instruction': '新的默认提示词'})
    assert read_node_config_strict(path)['instruction'] == '默认提示词'
    # Recreating an existing identity does not overwrite its settings either.
    assert client.post('/api/nodes/instances', json={'node_id': 'First', 'type_id': 'agent_node', 'graph_id': 'test'}).status_code == 200
    assert read_node_config_strict(path)['instruction'] == '默认提示词'
    second = client.post('/api/nodes/instances', json={'node_id': 'Second', 'type_id': 'agent_node', 'graph_id': 'test'})
    assert read_node_config_strict(second.json()['config_path'])['instruction'] == '新的默认提示词'
    from src.node_storage.node_config_service import node_config_service
    node_config_service.apply_webui_payload(path, {'fields': {'instruction': '创建时覆盖'}})
    assert read_node_config_strict(path)['instruction'] == '创建时覆盖'
    # Defaults are specific to Agent nodes.
    other = client.post('/api/nodes/instances', json={'node_id': 'Other', 'type_id': 'append_node', 'graph_id': 'test'})
    assert 'provider_id' not in read_node_config_strict(other.json()['config_path'])


@pytest.mark.parametrize('fields', [[], {'node_id': 'unsafe'}, {'tools': 'not-a-list'}, {'thinking': 'yes'},
                                  {'provider_id': 1}, {'reasoning_effort': 'invalid'}, {'video_seed': True},
                                  {'image_max_images': -2}])
def test_settings_reject_invalid_creation_defaults_without_writing(workspace, fields):
    with pytest.raises(HTTPException) as caught:
        save_defaults(fields)
    assert caught.value.status_code == 400
    assert 'creationDefaults' in caught.value.detail
    assert json.loads((workspace / 'config' / 'config.json').read_text(encoding='utf-8')) == {}


def test_all_builtin_fields_validate_and_selections_are_copied():
    result = validate_agent_creation_defaults({'agentNode': {'creationDefaults': AGENT_CONFIG_DEFAULTS}})
    result['tools'].append('test')
    assert AGENT_CONFIG_DEFAULTS['tools'] == []


def test_project_starter_agent_uses_creation_defaults_without_agent_preset(workspace):
    from src.web_backend import create_app
    from src.node_storage.node_config_service import read_node_config_strict

    fields = {
        'provider_id': 'preferred',
        'model': 'model-b',
        'instruction': '项目默认 Agent 提示词',
        'tools': ['system_tools'],
        'skills': [],
        'thinking': 'enabled',
        'remote_enabled': True,
        'remote_worker_id': 'worker-1',
    }
    save_defaults(fields)
    assert not (workspace / 'agent' / 'Agent.json').exists()

    client = TestClient(create_app(), client=("127.0.0.1", 12345))
    created = client.post(
        '/api/nodes/instances',
        json={'node_id': 'Agent', 'type_id': 'agent_node', 'name': 'Agent', 'graph_id': 'starter-proj'},
    )
    assert created.status_code == 200, created.text
    updated = client.post(
        '/api/nodes/instances/Agent/config?graph_id=starter-proj',
        json={'fields': {'working_path': str(workspace), 'remote_enabled': False, 'remote_worker_id': ''}},
    )
    assert updated.status_code == 200, updated.text
    config = read_node_config_strict(created.json()['config_path'])
    assert config['provider_id'] == 'preferred'
    assert config['model'] == 'model-b'
    assert config['instruction'] == '项目默认 Agent 提示词'
    assert config['tools'] == ['system_tools']
    assert config['thinking'] == 'enabled'
    assert config['working_path'] == str(workspace)
    assert config['remote_enabled'] is False
    assert config['remote_worker_id'] == ''
