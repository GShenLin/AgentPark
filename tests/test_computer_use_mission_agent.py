import base64
import json
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor import mission_agent as module
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.mission import MissionDirector
from src.computer_use.fast_actor.mission_research import DirectorResearch
from src.computer_use.fast_actor.model_routing import Endpoint
from src.computer_use_settings import ComputerUseSettings
from src.runtime_cancellation import CancellationSignal
from src.tool.base_tool import BaseTool


class Agent:
    def __init__(self):
        self.messages = []
        self.tools = BaseTool(self, prompt_overrides={})

    def addTool(self, name):
        self.tools.addTool(name)

    def Message(self, role, content, persist):
        assert not persist
        self.messages.append(dict(role=role, content=content))


def test_agent_leads_before_first_input_and_controls_research(tmp_path, monkeypatch):
    calls, searches = [], []
    agent = Agent()

    def create(provider, **kwargs):
        assert provider == 'model-provider' and kwargs['model_id'] == 'vision'
        assert kwargs['agent_config'].run_tools
        assert kwargs['agent_config'].web_search == 'enabled'
        assert kwargs['agent_config'].reasoning_effort == 'high'
        assert 'Expert instruction.' in kwargs['system_prompt']
        calls.append('created')
        return agent

    def search(**kwargs):
        searches.append(kwargs)
        return dict(note='Check the platform indicator.', sources=[dict(title='Guide', url='https://example.org/')])

    def send(current):
        assert current is agent and len(agent.messages) == 1
        funcs = agent.tools.function_map
        from src.tool.toolset_registry import resolve_toolset
        system_names = {t['function']['name'] for t,_ in resolve_toolset('system_tools')}
        assert set(funcs) == system_names | {'coordinate_mission', 'research_public', 'recall_evidence'}
        with pytest.raises(ValueError):
            funcs['research_public']('private goal')
        assert not searches
        assert 'platform' in funcs['research_public'](0)
        args = dict(action='revise', evidence='visible', actor='verify platform', planner='plan',
                    verifier='compare', review='review', hypothesis='route', counterexample='locked',
                    frames=[99], objective=None, navigation=None)
        with pytest.raises(ValueError, match='available_frames'):
            funcs['coordinate_mission'](**args)
        args['frames'] = [1]
        assert 'accepted' in funcs['coordinate_mission'](**args)
        calls.append('dispatch')

    monkeypatch.setattr(module, 'create_agent', create)
    monkeypatch.setattr(module, 'send_agent', send)
    settings = ComputerUseSettings(complex_mission=True)
    endpoint = Endpoint('model-provider', 'vision', 'high')

    def build(folder):
        research = DirectorResearch(LearningOptions(public_questions=['public topic']), search, None, folder)
        fields = dict(tools=['system_tools'], web_search='enabled')
        return module.AgentParkDirector(settings.director_profile, endpoint, 'Expert instruction.', folder, fields, research)

    director = MissionDirector(settings, endpoint, 'Expert instruction.', build, 'private goal', tmp_path,
                               'surface', CancellationSignal())
    image = ('view', 'image/jpeg', base64.b64encode(b'private image').decode())
    assert director.lead([image], []) == 'revise'
    assert 'verify platform' in director.operator_checkpoint()
    assert calls == ['created', 'dispatch']
    assert not agent.messages and 'coordinate_mission' not in agent.tools.function_map
    assert 'view_image' in agent.tools.function_map
    assert len(searches) == 1 and set(searches[0]) == {'query', 'cancel'}
    assert searches[0]['query'] == 'public topic'
    report = director.summary()['agent']
    assert report['runtime'] == 'Agent'
    assert report['research']['lookups'][0]['status'] == 'completed'
    assert 'private' not in json.dumps(report['research'])
    director.close()
