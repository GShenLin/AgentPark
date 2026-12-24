"""Exercise the saved project settings through the actual tool dispatch boundary."""
import json
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from src.computer_use.fast_actor import runtime
from src.computer_use.fast_actor.model_routing import actor_endpoint, auxiliary, learning_options
from src.computer_use_settings import ComputerUseSettings, FILENAME, load_computer_use_settings
from src.config_loader import ConfigLoader


@pytest.fixture
def project(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    config.mkdir()
    provider = config / 'modelProvider.json'
    provider.write_text('{"providers": {}}', encoding='utf8')
    monkeypatch.setenv(ConfigLoader.CONFIG_PATH_ENV, str(provider))
    return config


def test_task_contract_has_no_total_duration_budget():
    from inspect import signature
    from functions.computer_use_tools import start_desktop_task, start_desktop_task_declaration
    props = start_desktop_task_declaration['function']['parameters']['properties']
    assert 'timeout_sec' not in props and 'progress_timeout_sec' in props
    assert 'timeout_sec' not in signature(start_desktop_task).parameters
    assert 'timeout_sec' not in ComputerUseSettings.model_fields
    assert ComputerUseSettings().round_sec is None


def test_saved_project_api_is_local_and_rejects_invalid_changes(project, monkeypatch):
    import src.access_policy as access
    import src.web_backend as backend
    from src.node_storage import runtime_paths
    from src.web_backend.graph_runner_runtime import GraphRunnerRuntime

    root = project.parent
    monkeypatch.setattr('src.workspace_settings.get_workspace_root', lambda: str(root))
    monkeypatch.setattr(runtime_paths, '_get_graphs_dir', lambda: str(root/'memories'))
    monkeypatch.setattr(runtime_paths, '_get_runtime_root', lambda: str(root))
    monkeypatch.setattr(access, 'get_workspace_root', lambda: str(root))
    monkeypatch.setattr(GraphRunnerRuntime, '_ensure_graph_runner', lambda *args: None)
    monkeypatch.setattr(GraphRunnerRuntime, '_wake_graph_runner', lambda *args: None)
    client = TestClient(backend.create_app(), client=('127.0.0.1', 12345))
    url = '/api/settings/computer-use'
    activity = client.get(url+'/activity').json()
    assert activity['sessions'] == [] and isinstance(activity['now'], int)
    catalog = client.get('/api/settings').json()['sections']
    assert next(s for s in catalog if s['id'] == 'computer-use')['filename'] == FILENAME
    document = client.get(url).json()
    data = document['data']
    assert all(set(item) == {'provider_id', 'model', 'id', 'name', 'web_search', 'tools'}
               for item in document['director_profiles'])
    assert all('system_tools' in item['tools'] for item in document['director_profiles'])
    assert 'ComputerUseDirector' in {item['id'] for item in document['director_profiles']}
    assert data == ComputerUseSettings().model_dump() and not (project/FILENAME).exists()
    data.update(complex_mission=True, auto_learn=True, rounds=7, director_interval_sec=45, replay_frames=10)
    data['director'].update(source='custom', provider_id='director', model='oversight')
    data['planner'].update(source='custom', provider_id='planner', model='long-range')
    def save(body):
        return client.post(url, json={'content': json.dumps(body)})
    assert save(data).json()['data'] == data
    for invalid in (dict(director_profile='../bad'), dict(replay_frames=1), dict(memory_depth=0), dict(rounds=0), dict(timeout_sec=800), dict(assistance='off'), dict(actor=dict(source='actor')),
                    dict(research=dict(source='custom', provider_id='empty')), dict(apiKey='secret')):
        assert save(dict(data, **invalid)).status_code == 400
    assert client.get(url).json()['data'] == data == load_computer_use_settings().model_dump()
    assert json.loads((project/FILENAME).read_text(encoding='utf8')) == data
    from src.computer_use.fast_actor.learning import library
    from tests.test_computer_use_binding_memory import fact

    path = library.project_root()
    assert path == root/'data'/'computer_use'/'space-default'
    key = 'c'*64
    library.write_record(path/'bindings'/f'{key}.json', library.Page(application=key, bindings=[fact()]))
    route = url+'/library'
    row, = client.get(route).json()['records']
    mutation = dict(kind='bindings', key=key, space='default', revision=row['revision'],
                    index=0, action='correct', meaning='walk')
    assert client.post(route, json=mutation).json()['records'][0]['bindings'][0]['meaning'] == 'walk'
    assert client.post(route, json=mutation).status_code == 400
    assert client.post(route, json=dict(mutation, key='../bad')).status_code == 400
    assert save(dict(data, memory_space='second')).status_code == 200
    assert not client.get(route).json()['records']
    assert save(data).status_code == 200
    mutation.update(action='archive', revision=client.get(route).json()['records'][0]['revision'])
    assert not client.post(route, json=mutation).json()['records']
    assert len(list((path/'history'/'bindings').glob('*.json'))) == 2


def test_sources_and_optional_overrides_keep_provider_credentials_separate(monkeypatch):
    monkeypatch.setattr(ConfigLoader, 'get_provider_config', lambda _, key: dict(identity=key, model='provider-default'))
    agent = NS(provider_name='outer', config=dict(model='chat', identity='outer'))
    s = ComputerUseSettings(actor=dict(source='custom', provider_id='local', model='fast'),
                            review=dict(source='custom', provider_id='other', model='analyse', reasoning_effort='high'),
                            rounds=5, round_sec=30)
    actor = actor_endpoint(s.actor, agent, '', '', None)
    assert actor.provider_config() == dict(identity='local', model='fast', reasoningEffort='low')
    assert auxiliary(s.research, agent, actor).provider_config()['identity'] == 'outer'
    assert auxiliary(s.verifier, agent, actor, learning=True) == actor
    assert auxiliary(s.review, agent, actor).provider_config() == dict(identity='other', model='analyse', reasoningEffort='high')
    assert actor_endpoint(s.actor, agent, 'one', 'two', None).describe()['model'] == 'two'
    assert learning_options(s, None, live=True) is None
    args = learning_options(s, dict(rounds=2, round_sec=None), live=True)
    assert args.rounds == 2 and args.round_sec is None
    with pytest.raises(Exception):
        learning_options(s, dict(mission='legacy'), live=True)
    assert agent.config == dict(identity='outer', model='chat')


def test_tool_loads_project_defaults_and_routes_campaign_without_device_input(project, monkeypatch):
    from functions.computer_use_tools import start_desktop_task

    settings = dict(rounds=7, complex_mission=True, auto_learn=False,
                    use_websocket=False, enable_hud=False, coast_ms=250, game_steps=80, assistance='parallel')
    for role in ('actor', 'verifier', 'planner', 'review', 'research', 'director'):
        settings[role] = dict(source='custom', provider_id=role, model=f'{role}-model', reasoning_effort='medium')
    (project/FILENAME).write_text(json.dumps(settings), encoding='utf8')
    seen = {}
    class Actor:
        def __init__(self, service, client, config):
            seen['actor'] = client
            self.live_memory = object()
        def run(self, **kwargs):
            advisor = kwargs['advisor']
            if advisor is None:
                seen['solo'] = True
                return NS(to_tool_payload=lambda: dict(status='completed'))
            seen['director'] = advisor.director.endpoint.describe()
            seen['verifier'] = advisor.client
            assert advisor.share_image
            return NS(interrupt_reason=None, to_tool_payload=lambda: dict(status='completed'))
    class Campaign:
        def __init__(self, options, *args):
            self.rounds = []
            self.bindings = NS(application='app')
            self.cancel = None
            self.stop = None
            assert options.rounds == 7
        def prepare(self, actor, reviewer, search, *, planner, timing_actor, external_search):
            seen['timing_actor'] = timing_actor()
            seen['planner'] = planner()
            seen['review'] = reviewer()
            seen['search'] = search.keywords['provider_config'] if search else None
        def complete(self, *args):
            self.stop = 'completed'
        def payload(self):
            return dict(stop=self.stop)

    created = []
    def create_lead(provider, **kwargs):
        created.append((provider, kwargs['model_id']))
        from src.tool.base_tool import BaseTool
        lead = NS(messages=[], config={})
        lead.tools = BaseTool(lead, prompt_overrides={})
        lead.addTool = lead.tools.addTool
        return lead

    monkeypatch.setattr('src.computer_use.fast_actor.mission_agent.create_agent', create_lead)
    monkeypatch.setattr(ConfigLoader, 'get_provider_config', lambda _, key: dict(identity=key))
    monkeypatch.setattr(runtime, 'current_tool_task', lambda: object())
    monkeypatch.setattr(runtime, 'get_service', lambda: NS(actor_reference=lambda *a: (None, NS())))
    monkeypatch.setattr(runtime, 'owner_for_agent', lambda _: 'test')
    monkeypatch.setattr(runtime, 'FastDesktopActor', Actor)
    monkeypatch.setattr(runtime, 'Campaign', Campaign)
    monkeypatch.setattr(runtime, 'profile_folder', lambda agent: project)
    monkeypatch.setattr(runtime, 'report_tool_progress', lambda *a, **kw: None)
    agent = NS(provider_name='outer', config={'model': 'chat'})
    def run(**kw):
        from src.computer_use.realtime.action_space import LIVE_ALL_CONTROLS
        result = json.loads(start_desktop_task('test', controls='all', observation_id='test',
                                               area=dict(x=0, y=0, width=1280, height=720), agent=agent, **kw))
        assert result['status'] == 'completed', result
        assert result['computer_use']['game_controls'] == list(LIVE_ALL_CONTROLS)
        return result['computer_use']
    result = run()
    assert result['complex_mission'] and result['learning']
    assert seen['director']['model'] == 'director-model'
    assert seen['timing_actor'].config.model == seen['actor'].config.model == 'actor-model'
    assert result['tracking']['coast_ms'] == 250
    assert 'timeout_sec' not in result and result['max_steps'] == 80 and seen['search'] is None
    result = run(max_steps=4, learning=dict(public_questions=['public question']))
    assert 'timeout_sec' not in result and result['max_steps'] == 4
    assert seen['search']['identity'] == 'research' and seen['search']['model'] == 'research-model'
    for key in ['actor', 'verifier', 'planner', 'review']:
        client = seen[key]
        assert client.config.provider_id == key == client._load_provider_config()['identity']
        assert not client.config.use_websocket and not client.config.enable_hud
        assert client.config.model == key+'-model' and client.config.reasoning_effort == 'medium'
    assert 'identity' not in json.dumps(result) and agent.config == {'model': 'chat'}
    settings.update(complex_mission=False, auto_learn=True, director_profile='Missing')
    (project/FILENAME).write_text(json.dumps(settings), encoding='utf8')
    solo = run()
    assert seen['solo'] and not solo['learning'] and not solo['complex_mission']
    assert list(solo['models']) == ['actor'] and solo['assistance'] == 'off'
    assert created == [('director', 'director-model')] * 2
