"""Offline regression tests for limitation review prompts, schemas, and opposing case contracts."""
from __future__ import annotations

from collections.abc import Mapping
import json
from threading import Event
from typing import get_type_hints

from src.computer_use.fast_actor.learning import contracts
from src.computer_use.fast_actor.learning.bindings import ControlReview, verify_controls
from src.computer_use.fast_actor.learning.contracts import Prerequisite
from src.computer_use.fast_actor.learning.navigation import INSTRUCTIONS as PLANNER_INSTRUCTIONS
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.limitation_memory import LimitationKey
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger
from src.computer_use.fast_actor.progress_context import build_context
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient


def _stub_client(responses: list[dict], captured: list[dict]) -> OpenAIResponsesFastVisionClient:
    client = object.__new__(OpenAIResponsesFastVisionClient)
    client.last_structured_review = None

    def fake_request(*, instructions, tool, prompt_text, images, cancel):
        captured.append(dict(instructions=instructions, tool=tool, prompt_text=prompt_text, images=images))
        return json.dumps(responses.pop(0), ensure_ascii=False)

    client._request_function = fake_request
    return client


def _observe(ledger: ProgressLedger, index: int, *, control='w'):
    return ledger.observe(('app',), index, ('screen', 'image/jpeg', str(index)), [control] if control else [], True)


def test_outbound_review_requests_clarify_limitation_boundary_for_effect_and_control_reviews():
    effect_reply = dict(
        place='stone wall', revisit=None, effect='obstructed',
        goal_progress='neutral', affected_subject='unrelated_or_view',
        limitation='',
        evidence='Close wall fills AFTER frame; player displacement cannot be verified.',
        milestone='', note='',
    )
    control_reply = dict(
        place='courtyard', revisit=None, effect='uncertain',
        goal_progress='unclear', affected_subject='unclear',
        limitation='resource insufficient',
        evidence='Bottom-right HUD shows resource insufficient; action outcome unclear.',
        milestone='', note='',
        tracked_objective=None, current_landmark=None, availability=None, waypoint=None, bindings=[],
    )
    captured: list[dict] = []
    client = _stub_client([effect_reply, control_reply], captured)
    images = [('BEFORE #1', 'image/jpeg', 'a'), ('AFTER #2', 'image/jpeg', 'b')]

    reviewed_effect = client.verify_effect(prompt_text='{"dispatched":["w"]}', images=images, cancel=Event())
    reviewed_control = verify_controls(client, prompt_text='{"dispatched":["e"]}', images=images, cancel=Event())

    assert isinstance(reviewed_effect, EffectReview) and reviewed_effect.limitation == ''
    assert isinstance(reviewed_control, ControlReview) and reviewed_control.limitation == 'resource insufficient'
    assert len(captured) == 2

    for req in captured:
        instructions = req['instructions']
        limit_desc = req['tool']['parameters']['properties']['limitation']['description']
        assert req['tool']['strict'] is True
        assert 'explicit on-screen denial' in instructions
        assert '""' in instructions and 'occlusion' in instructions and 'unverified movement' in instructions
        assert 'uncertain' in instructions and 'view_only' in instructions and 'maintenance' in instructions
        assert 'BEFORE/AFTER comparison' in instructions and 'latest frame' in instructions
        assert '""' in limit_desc and 'occlusion' in limit_desc and 'terminal state' in limit_desc

    # Bound ControlReview request additionally guards availability=unavailable against occlusion/unverified movement.
    control_instructions = captured[1]['instructions']
    assert 'availability=unavailable' in control_instructions
    assert 'unverified movement' in control_instructions


def test_observation_difficulty_without_explicit_denial_does_not_pollute_memory_while_real_denials_persist():
    ledger = ProgressLedger(None)
    _observe(ledger, 1, control=None)

    # Opposing case 1: real explicit denial coexisting with effect='uncertain' and effect='view_only'.
    real_uncertain = EffectReview(
        place='arena', revisit=None, effect='uncertain',
        goal_progress='unclear', affected_subject='unclear',
        limitation='暗源不足',
        evidence='右下角显示“暗源不足”，出招效果未能确认。', milestone='', note='',
    )
    real_view_only = ControlReview(
        place='gate', revisit=None, effect='view_only',
        goal_progress='neutral', affected_subject='unrelated_or_view',
        limitation='此处无法使用召唤类影之武装',
        evidence='转身前后均显示“此处无法使用召唤类影之武装”。', milestone='', note='',
        tracked_objective=None, current_landmark=None, availability=None, waypoint=None, bindings=[],
    )
    ledger.record(_observe(ledger, 2, control='q'), real_uncertain)
    ledger.record(_observe(ledger, 3, control='move_relative'), real_view_only)

    # Opposing case 2: occlusion / unverified movement / terminal state with empty limitation.
    occlusion = EffectReview(
        place='narrow alley', revisit=None, effect='obstructed',
        goal_progress='neutral', affected_subject='unrelated_or_view',
        limitation='',
        evidence='近景被乱石墙遮满，无法确认角色位移或石阶。', milestone='', note='',
    )
    unverified_move = ControlReview(
        place='narrow alley', revisit=None, effect='uncertain',
        goal_progress='unclear', affected_subject='unclear',
        limitation='',
        evidence='斗笠与遮布木物占据近景，未见明确脱离夹位或登阶。', milestone='', note='',
        tracked_objective=None, current_landmark=None, availability=None, waypoint=None, bindings=[],
    )
    ledger.record(_observe(ledger, 4, control='w'), occlusion)
    ledger.record(_observe(ledger, 5, control='s'), unverified_move)

    # General comparisons stay intact in history, while empty limitations never enter live or handoff memory.
    report = ledger.report()
    assert len(report['history']) == 4
    assert report['history'][2]['evidence'] == occlusion.evidence and 'limitation' not in report['history'][2]
    assert report['history'][3]['evidence'] == unverified_move.evidence and 'limitation' not in report['history'][3]
    assert ledger.context()['earlier_limitations'] == [
        {'view': 2, 'place': 'arena', 'message': '暗源不足'},
        {'view': 3, 'place': 'gate', 'message': '此处无法使用召唤类影之武装'},
    ]
    assert [(item['place'], item['limitation']) for item in report['limitations']] == [
        ('arena', '暗源不足'),
        ('gate', '此处无法使用召唤类影之武装'),
    ]

    # Existing valid cross-round prerequisites are not displaced by occlusion/unverified-movement comparisons.
    strategy = Strategy()
    strategy.prerequisites.append(Prerequisite(place='bridge', limitation='requires key', evidence='lock icon'))
    strategy.remember(report)
    assert [(p.place, p.limitation) for p in strategy.prerequisites] == [
        ('bridge', 'requires key'),
        ('arena', '暗源不足'),
        ('gate', '此处无法使用召唤类影之武装'),
    ]


def test_downstream_prompts_and_identity_contract_cleanup():
    ledger = ProgressLedger(None)
    _observe(ledger, 1, control=None)
    ledger.record(_observe(ledger, 2), EffectReview(
        place='door', revisit=None, effect='maintenance',
        goal_progress='neutral', affected_subject='unrelated_or_view',
        limitation='locked', evidence='locked banner shown', milestone='', note='',
    ))
    recheck = ledger.context()['recheck']
    assert 'current frame' in recheck and 'control failed' in recheck and 'occlusion' in recheck

    strategy = Strategy()
    strategy.prerequisites.append(Prerequisite(place='door', limitation='locked', evidence='locked banner shown'))
    for replanned in (False, True):
        prompt = strategy.visual_prompt([], replanned=replanned)
        assert 'previous_requirements are historical BEFORE/AFTER comparison notes' in prompt
        assert 'broken controls' in prompt
        assert 'occlusion, unverified movement, or lack of visual proof' in prompt

    assert 'never treat occlusion, unverified movement, missing landmarks, or lack of visual proof' in PLANNER_INSTRUCTIONS

    # Exact identity key type in progress_context and removal of unused prerequisite_key.
    hints = get_type_hints(build_context)
    assert hints['limitations'] == Mapping[LimitationKey, dict]
    assert not hasattr(contracts, 'prerequisite_key')
