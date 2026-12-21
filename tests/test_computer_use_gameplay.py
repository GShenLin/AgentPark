"""Viewport restrictions, calibrated prompt handoff and end-to-end actor tool contract."""
from contextlib import contextmanager
from dataclasses import replace
import json
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use import runtime
from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor import FastActorConfig, FastActorDecision, reflex, vision_client
from src.computer_use.fast_actor.gameplay import Gameplay, GameplayView
from src.computer_use.fast_actor.loop import _match_window
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.policy import Policy
from src.computer_use.realtime.vision import Detector
from src.tool.base_tool import BaseTool
from src.tool.tool_tasks import tool_task_scope
from tests.test_computer_use_actor_plans import (
    ANCHOR, AREA, EXTEND, GOAL, HOLD, LOCAL, WINDOW, Source, check_private, game, run_actor, select,
)


@pytest.mark.parametrize('bad', ['foreign', 'expired', 'focus', 'hud', 'controls', 'window', 'budget'])
def test_scope_is_checked_before_sharing_or_acting(game, bad):
    service, backend = game
    scope = select(service, 'other' if bad == 'foreign' else 'owner')
    if bad == 'expired':
        service.observations[scope.observation_id].created -= 90
    if bad == 'focus':
        backend.focused = False
    if bad == 'hud':
        backend.pixels[24:44, 36:56] = 0
    calls = []
    def decide_gameplay(**kw):
        calls.append(kw)
        if bad == 'window':
            return FastActorDecision(kind='select_window', window_id=88, summary='escape')
        if bad == 'budget':
            return FastActorDecision(kind='act_sequence', steps=[HOLD], continuation=EXTEND, summary='over')
        return FastActorDecision(kind='act_sequence', steps=[dict(HOLD, key='f')], summary='unauthorized')
    if bad == 'budget':
        result = run_actor(service, SimpleNamespace(decide_gameplay=decide_gameplay), budget=1, gameplay=scope)
        assert result.status == 'error' and result.llm_turns == 1
    else:
        with pytest.raises(ComputerUseError):
            run_actor(service, SimpleNamespace(decide_gameplay=decide_gameplay), gameplay=scope)
    assert len(calls) == int(bad in ('controls', 'window', 'budget'))
    assert backend.events == []


def test_long_gameplay_plan_respects_only_explicit_time_budget(game):
    service, _ = game
    scope = select(service)
    ref = service.observations[scope.observation_id]
    decision = FastActorDecision(kind='act_sequence', summary='continue', steps=[dict(HOLD, duration_ms=8200)],
                                 continuation=dict(EXTEND, review_at_ms=5500, max_ms=12000))
    bound = GameplayView(scope, ref).bind(decision)
    assert bound.continuation.segment(bound.steps)[-1].at_ms == 8200
    with pytest.raises(ComputerUseError, match='budget'):
        GameplayView(scope.model_copy(update=dict(max_ms=9000)), ref).bind(decision)


def test_crop_mapping_and_identity_validation(game):
    service, _ = game
    scope = select(service, controls=['f'])
    ref = service.observations[scope.observation_id]
    view = GameplayView(scope, ref)
    bound = view.bind(FastActorDecision(kind='reflex', summary='on cue', reflex=dict(
        anchor=LOCAL, target=LOCAL, search=LOCAL, zone=LOCAL, control='f')))
    assert bound.reflex.anchor.model_dump() == bound.reflex.zone.model_dump() == ANCHOR
    with pytest.raises(ComputerUseError):
        view.image(replace(ref, window=dict(WINDOW, pid=901)))
    with pytest.raises(ComputerUseError):
        view.live_image(Frame(1, 1., 1., np.zeros((140, 192, 4), np.uint8)))
    with pytest.raises(ComputerUseError, match='bounds'):
        view.live_image(Frame(2, 1., 1., np.zeros((141, 192, 4), np.uint8)))
    assert _match_window([WINDOW], 'another app') is None


def test_scoped_result_does_not_expose_a_replaced_viewport_after_input(game):
    service, backend = game
    scope = select(service)
    before = []
    def decide_gameplay(**kwargs):
        before.append(kwargs['images'])
        backend.pixels[24:44, 36:56] = 0  # the post-input desktop differs from the live fixture
        return FastActorDecision(kind='act_sequence', summary='step', steps=[dict(HOLD, duration_ms=60)])
    result = run_actor(service, SimpleNamespace(decide_gameplay=decide_gameplay), gameplay=scope)
    assert backend.events == [('w', True), ('w', False)] and len(before) == 1
    assert result.status == 'blocked' and 'After gameplay' in result.summary
    assert result.final_observation is None and 'screenshots' not in result.to_tool_payload()


def calibrate(service, backend):
    ref = service.observations[select(service).observation_id]
    target = dict(ANCHOR, x=62, y=60)
    p = Policy(target=target, anchor=ANCHOR, search=AREA, zone=AREA, control='f', max_actions=1,
               tuning=dict(paused=True))
    key = service.cues.remember(ref, p, Detector(ref, p), None)
    backend.pixels[60:80, 62:82] = 30
    return key


def test_actor_approaches_locally_calibrated_cue_that_is_not_yet_visible(game, monkeypatch):
    service, backend = game
    key = calibrate(service, backend)
    scope = select(service, controls=['w', 'f'], cue_id=key)
    calls = []

    class Moving(Source):
        @contextmanager
        def run(self, token):
            put = self.frames.put
            def render(frame):
                if ('w', True) in backend.events:
                    frame.pixels[60:80,62:82] = frame.pixels[24:44,36:56]
                put(frame)
            self.frames.put = render
            with super().run(token):
                yield
    monkeypatch.setattr(reflex, 'WgcStream', Moving)

    def request(client, **kwargs):
        calls.append(kwargs)
        check_private(kwargs['images'], kwargs['prompt_text'])
        assert key not in str(kwargs)
        assert kwargs['tool']['strict'] is False
        fields = kwargs['tool']['parameters']['properties']
        assert 'maxItems' not in fields['steps']
        assert fields['steps']['items']['anyOf'][0]['properties']['key']['enum'] == ['w']
        policy = fields['reflex']['properties']
        assert policy['control']['enum'] == ['f']
        assert policy['approach']['properties']['key']['enum'] == ['w']
        assert 'diagonal' not in policy['approach']['properties']
        assert fields['continuation']['properties']['controls']['items']['enum'] == ['w']
        assert policy['target']['properties']['x']['enum'] == [30]
        assert 'enum' not in policy['search']['properties']['x']
        if len(calls) == 1:
            search = dict(x=22, y=30, width=80, height=62)  # exclude the matching icon in the static HUD
            return json.dumps(dict(kind='reflex', summary='wait for prompt while walking', reflex=dict(
                target=dict(LOCAL, x=30, y=40), anchor=LOCAL, search=search,
                zone=search, control='f', timeout_ms=1400,
                approach=dict(key='w',max_ms=900,overlap_ms=70))))
        return json.dumps(dict(kind='blocked',summary='need visible confirmation'))
    monkeypatch.setattr(vision_client.OpenAIResponsesFastVisionClient, '_request_function', request)
    result = run_actor(service, vision_client.OpenAIResponsesFastVisionClient(FastActorConfig()), gameplay=scope)
    assert len(calls) == 2 and result.status == 'blocked'
    assert backend.events == [('w', True), ('f', True), ('w', False), ('f', False)]
    assert result.turn_timings[0].reflex['handoff_gap_ms'] < 0


def test_gameplay_cue_binds_control_target_and_authorized_viewport(game):
    service, backend = game
    key = calibrate(service, backend)
    scope = select(service, controls=['w','f'], cue_id=key)
    ref = service.observations[scope.observation_id]
    view = GameplayView(scope, ref, cues=service.cues)
    assert view.choices.timed == ('w',) and key not in repr(view.choices)
    ambiguous = Policy(target=dict(ANCHOR, x=62, y=60), anchor=ANCHOR, search=AREA, zone=AREA,
                       control='f', max_actions=1)
    with pytest.raises(ComputerUseError, match='fixed HUD'):
        Detector(ref, ambiguous, cue=service.cues.require(key, ref, ambiguous))
    with pytest.raises(ComputerUseError, match='authorized'):
        view.bind(FastActorDecision(kind='act_sequence',summary='bad',steps=[dict(HOLD,key='f')]))
    with pytest.raises(ComputerUseError, match='calibrated'):
        view.bind(FastActorDecision(kind='reflex', summary='wrong template', reflex=dict(
            target=LOCAL, anchor=LOCAL, search=LOCAL, zone=LOCAL, control='f')))
    with pytest.raises(ComputerUseError, match='authorized'):
        view.bind(FastActorDecision(kind='reflex', summary='unapproved direction', reflex=dict(
            target=dict(LOCAL, x=30, y=40), anchor=LOCAL, search=LOCAL, zone=LOCAL, control='f',
            approach=dict(key='w',max_ms=800,diagonal=dict(key='a',duration_ms=120)))))
    smaller = Gameplay(**dict(scope.model_dump(),area=dict(AREA,width=30)))
    with pytest.raises(ComputerUseError, match='outside'):
        GameplayView(smaller, ref, cues=service.cues)
    service.cues.forget(ref.owner)
    with pytest.raises(ComputerUseError, match='expired'):
        GameplayView(scope, ref, cues=service.cues)


def test_tool_uses_only_game_pixels_for_a_scoped_timed_action(desktop_defaults, game, tmp_path, monkeypatch):
    service, backend = game
    from src.computer_use.fast_actor import loop
    class Hud:
        def start(self, *args, **kwargs): return True
        def update_status(self, *args, **kwargs): pass
        def hide(self): pass
        def close(self): pass
    monkeypatch.setattr(loop, 'DesktopOverlayHud', Hud)
    calls = []

    def request(client, **kwargs):
        calls.append(kwargs)
        check_private(kwargs['images'], kwargs['prompt_text'])
        schema = kwargs['tool']['parameters']
        assert 'launch_app' not in str(schema) and 'click' not in str(schema)
        if len(calls) == 1:
            return json.dumps(dict(kind='act_sequence', summary='step', steps=[dict(HOLD, duration_ms=100)]))
        return json.dumps(dict(kind='done', summary='verified'))

    monkeypatch.setattr(vision_client.OpenAIResponsesFastVisionClient, '_request_function', request)
    agent = SimpleNamespace(config={}, _agentpark_node_directory=str(tmp_path))
    agent.tools = tools = BaseTool(agent)
    tools.addTool('computer_use_tools')
    with tool_task_scope(agent):
        scope = select(service, runtime.owner_for_agent(agent))
        data = tools.execute_tool_result('start_desktop_task', dict(
            gameplay=scope.model_dump(), goal=GOAL, max_steps=2))
        if data.status == 'running':
            data = tools.execute_tool_result('wait_tool_task', dict(task_id=data.result['task_id'], wait_seconds=5))
        response = json.loads(data.model_output())
        assert response.get('actor_status') == 'completed', response.get('error')
        assert response['turn_timings'][0]['reflex']['continuation'] == 'disabled'
        assert backend.events == [('w', True), ('w', False)] and len(calls) == 2


def test_authorized_game_button_overlaps_walking_and_turning(game):
    service, backend = game
    scope = select(service, controls=['w', 'move_relative', 'mouse_left'])
    pulse = dict(action='hold_mouse', mouse_button='left', duration_ms=130, at_ms=90)
    decision = FastActorDecision(kind='act_sequence', summary='overlap', steps=[
        HOLD, dict(action='move_relative', dx=80, dy=0), pulse])
    view = GameplayView(scope, service.observations[scope.observation_id])
    for invalid in [dict(pulse, mouse_button='right'), dict(pulse, area=AREA)]:
        with pytest.raises(ComputerUseError):
            view.bind(decision.model_copy(update=dict(steps=[invalid])))
    def verify(key, area, hold):
        if key == 'mouse_left':
            assert area.model_dump() == AREA
        return True
    backend.verify_reflex = verify
    backend.relative = lambda dx,dy: backend.events.append((dx,dy))
    choices = iter([decision, FastActorDecision(kind='done', summary='verified')])
    result = run_actor(service, SimpleNamespace(decide_gameplay=lambda **kw: next(choices)), gameplay=scope)
    assert result.status == 'completed'
    log = backend.events
    start, end = log.index(('mouse_left', True)), log.index(('mouse_left', False))
    assert log[0] == ('w', True) and ('w', False) in log[end+1:]
    assert any(isinstance(x, int) for x,y in log[start+1:end])
    assert sum(x for x,y in log if isinstance(x,int)) == 80
