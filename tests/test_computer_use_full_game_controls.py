"""Full game controls across discovery, learning and combat, without changing desktop tasks."""
from types import SimpleNamespace as NS

import pytest
from jsonschema import Draft202012Validator

from functions.computer_use_tools import start_desktop_task_declaration
from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.advice_contracts import AdviceReceipt
from src.computer_use.fast_actor.learning.attempt import Attempt, Review
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.fast_actor.runtime import _resolve_gameplay
from src.computer_use.realtime.action_space import LIVE_ALL_CONTROLS
from src.computer_use.realtime.move_clock import GuardPlan


def resolve(controls):
    def reference(owner, raw, cancel):
        assert isinstance(raw['controls'], list)
        return None, NS()

    scope, _ = _resolve_gameplay(
        service=NS(actor_reference=reference), owner='test', cancel=None,
        window_hint='', gameplay=None, controls=controls, observation_id='test',
        area=dict(x=0, y=0, width=1280, height=720), anchor=None, status_region=None,
    )
    return scope


def test_game_control_declaration_and_scope():
    schema = start_desktop_task_declaration['function']['parameters']['properties']['controls']
    validator = Draft202012Validator(schema)
    assert validator.is_valid('all') and validator.is_valid(['w', 'ctrl'])
    for invalid in ('any', ['all'], [], ['w', 'w'], ['other']):
        assert not validator.is_valid(invalid)
    with pytest.raises(ComputerUseError):
        resolve('any')
    assert resolve(None) is None
    scope = resolve('all')
    assert scope.live and scope.controls == list(LIVE_ALL_CONTROLS)
    assert set('abcdefghijklmnopqrstuvwxyz0123456789').issubset(scope.controls)
    assert {'mouse_left', 'mouse_middle', 'mouse_right', 'move_relative',
            'tab', 'enter', 'escape', 'ctrl', 'shift'} <= set(scope.controls)
    assert resolve(['w']).controls == ['w']
    for combat in (True, False):
        schema = live_tool(scope.controls, learning=True, in_combat=combat)['parameters']
        guard = schema['properties']['guard']['anyOf'][0]
        assert set(guard['properties']['control']['enum']) == set(scope.controls) - {'move_relative'}


@pytest.mark.parametrize('controls', ['all', ['w', 'mouse_left', 'mouse_right']])
def test_restore_ctrl_guard_and_commit_after_traversal(controls):
    strategy = Strategy()
    saved = GuardPlan(control='ctrl', hold_ms=360, earliest_ms=430, latest_ms=70)
    strategy.default_guard = saved
    attempt = Attempt(LearningOptions(), strategy, ControlMemory('sample', None))
    scope = resolve(controls)
    attempt.bind(scope)
    short = attempt.episode.short
    assert strategy.default_guard is saved
    if controls == 'all':
        assert short.standby_guard is saved
    else:
        assert short.standby_guard is None
        assert "Missing controls: ['ctrl']" in attempt.instructions
    for i, drive in enumerate([dict(view='pan', keys=['w'], travel=True),
                               dict(view='pan', keys=[], button='mouse_left')], 1):
        attempt.current = Review(i, float(i), AdviceReceipt(i, None, 0), False)
        decision = Decision(kind='drive', summary='test', drive=drive)
        attempt.commit(decision, i, False)
        assert short.guard is (saved if i == 2 and controls == 'all' else None)
