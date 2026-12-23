"""Offline schema, prompt, diagnostics, and end-to-end wire tests for progress attribution."""
from __future__ import annotations

from itertools import product
import json
from threading import Event
from time import monotonic, sleep
from typing import get_args

import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.advisory_diagnostics import format_advisory_error
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.bindings import ControlMemory, ControlReview
from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger, REVIEW
from src.computer_use.fast_actor.progress_attribution import (
    ATTRIBUTION_INSTRUCTIONS,
    AffectedSubject,
    GoalProgress,
)
from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient


def _wait_advisor(advisor: ParallelAdvisor) -> None:
    deadline = monotonic() + 3.0
    while (advisor._active or advisor._pending) and monotonic() < deadline:
        sleep(0.002)
    assert advisor._active is None and advisor._pending is None


def test_strict_schemas_prompt_consistency_and_validation_error_formatting():
    """Verify EffectReview & ControlReview strict schemas, non-contradictory prompt, and safe error formatting."""
    for model in (EffectReview, ControlReview):
        schema = model.model_json_schema()
        assert schema['additionalProperties'] is False
        assert set(schema['required']) == set(schema['properties'])
        assert set(schema['properties']['goal_progress']['enum']) == {
            'advances_goal',
            'matches_requested_check',
            'setback_or_reset',
            'neutral',
            'unclear',
        }
        assert set(schema['properties']['affected_subject']['enum']) == {
            'goal_target',
            'route_or_stage',
            'self_only',
            'unrelated_or_view',
            'unclear',
        }

    assert ATTRIBUTION_INSTRUCTIONS in REVIEW
    assert 'Distinguish a normal progression goal from an explicit check/experiment goal.' in REVIEW
    assert 'When the current goal does NOT explicitly request observing that failure' in REVIEW
    assert 'do not label a non-route self check as crossed' in REVIEW
    assert 'required for effect=crossed or player-guided relocation' in REVIEW

    with pytest.raises(ValidationError) as bad_gp:
        EffectReview.model_validate({
            'place': 'hall', 'revisit': None, 'effect': 'objective_changed',
            'goal_progress': 'bogus_value', 'affected_subject': 'self_only',
            'limitation': '', 'evidence': 'changed', 'milestone': '', 'note': '',
        })
    assert format_advisory_error(bad_gp.value) == (
        'ValidationError: EffectReview validation failed: goal_progress: invalid enum value'
    )

    with pytest.raises(ValidationError) as missing_as:
        EffectReview.model_validate({
            'place': 'hall', 'revisit': None, 'effect': 'objective_changed',
            'goal_progress': 'setback_or_reset',
            'limitation': '', 'evidence': 'changed', 'milestone': '', 'note': '',
        })
    assert format_advisory_error(missing_as.value) == (
        'ValidationError: EffectReview validation failed: affected_subject: required field missing'
    )


def test_end_to_end_live_and_desktop_review_and_accounting_paths_add_zero_extra_calls():
    """Drive real structured_review paths (verify_controls + verify_effect) into ParallelAdvisor and Strategy."""
    live_calls: list[dict] = []
    live_replies = iter([
        json.dumps({
            'place': 'stone terrace', 'revisit': None, 'effect': 'objective_changed',
            'goal_progress': 'setback_or_reset', 'affected_subject': 'self_only',
            'limitation': '', 'evidence': 'black defeat overlay appeared',
            'milestone': 'combat defeat', 'note': '',
            'tracked_objective': None, 'current_landmark': None,
            'availability': None, 'waypoint': None, 'bindings': [],
        }),
        json.dumps({
            'place': 'stair foot', 'revisit': None, 'effect': 'verified_action',
            'goal_progress': 'setback_or_reset', 'affected_subject': 'self_only',
            'limitation': '', 'evidence': 'own gauge dropped while enemy unchanged',
            'milestone': 'self damaged', 'note': '',
            'tracked_objective': None, 'current_landmark': None,
            'availability': None, 'waypoint': None, 'bindings': [],
        }),
        json.dumps({
            'place': 'stone terrace', 'revisit': None, 'effect': 'verified_action',
            'goal_progress': 'unclear', 'affected_subject': 'unclear',
            'limitation': '', 'evidence': 'weapon swing and splash without visible target drop',
            'milestone': 'possible hit', 'note': '',
            'tracked_objective': None, 'current_landmark': None,
            'availability': None, 'waypoint': None, 'bindings': [],
        }),
        json.dumps({
            'place': 'shrine', 'revisit': -1, 'effect': 'crossed',
            'goal_progress': 'matches_requested_check', 'affected_subject': 'self_only',
            'limitation': '', 'evidence': 'self check mislabeled as crossed',
            'milestone': 'fake return', 'note': '',
            'tracked_objective': None, 'current_landmark': None,
            'availability': None, 'waypoint': None, 'bindings': [],
        }),
    ])

    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'openai'})

    def stub_live(*, instructions, tool, prompt_text, images, cancel):
        live_calls.append(dict(instructions=instructions, tool=tool, prompt_text=prompt_text))
        return next(live_replies)

    client._request_function = stub_live
    ledger = ProgressLedger(60, prior_landmarks=('shrine',), return_landmark='shrine')
    advisor = ParallelAdvisor(client, share_image=True, progress=ledger)
    advisor.bindings = ControlMemory('offline-game', None)
    advisor.controls = ('w', 'a', 's', 'shift', 'mouse_left')
    advisor.mission_evidence = MissionEvidence(None)

    advisor.consult(scope=(1,), goal='Clear stage', steering=[], trace=[], live=True, controls=(),
                    images=[('view', 'image/jpeg', 'f1')], cancel=Event())
    for idx, ctrls in ((2, ('w',)), (3, ('shift', 's', 'a')), (4, ('mouse_left', 'w')), (5, ('w',))):
        advisor.consult(scope=(1,), goal='Clear stage', steering=[], trace=[], live=True, controls=ctrls,
                        images=[('view', 'image/jpeg', f'f{idx}')], cancel=Event())
        _wait_advisor(advisor)

    stats = advisor.close()
    assert stats['error'] is None
    assert len(live_calls) == 4
    for call in live_calls:
        assert call['tool']['name'] == 'verify_effect' and call['tool']['strict'] is True
        assert 'goal_progress' in call['tool']['parameters']['properties']
        assert 'affected_subject' in call['tool']['parameters']['properties']

    progress = stats['progress']
    expected_denials = [
        'setback_or_reset', 'setback_or_reset', 'unclear_goal_progress', 'non_route_crossing_subject',
    ]
    assert progress['credited_count'] == 0 and progress['confirmed_results'] == []
    assert progress['last_verified'] is None and progress['passages'] == [] and progress['returned'] is False
    assert [r['comparison']['credited'] for r in stats['reviews']] == [False, False, False, False]
    assert [r['comparison']['credit_denied'] for r in stats['reviews']] == expected_denials
    assert [o['credit_denied'] for o in advisor.mission_evidence.snapshot().outcomes] == expected_denials
    assert [t['credit_denied'] for t in ledger.context()['transitions']] == expected_denials[-3:]
    strategy = Strategy()
    strategy.remember(progress)
    assert list(strategy.objectives) == [] and list(strategy.places) == []

    # Plain desktop path (verify_effect -> ParallelAdvisor -> ProgressLedger).
    desktop_calls: list[dict] = []
    desktop_client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'openai'})

    def stub_desktop(*, instructions, tool, prompt_text, images, cancel):
        desktop_calls.append(dict(instructions=instructions, tool=tool))
        if tool['name'] == 'submit_advice':
            return json.dumps({'note': ''})
        return json.dumps({
            'place': 'editor', 'revisit': None, 'effect': 'verified_action',
            'goal_progress': 'advances_goal', 'affected_subject': 'goal_target',
            'limitation': '', 'evidence': 'status bar shows Saved',
            'milestone': 'document saved', 'note': '',
        })

    desktop_client._request_function = stub_desktop
    desktop_ledger = ProgressLedger(60)
    desktop_advisor = ParallelAdvisor(desktop_client, share_image=True, progress=desktop_ledger)
    desktop_advisor.consult(scope=(2,), goal='Save file', steering=[], trace=[], live=False, controls=(),
                            images=[('win', 'image/jpeg', 'd1')], cancel=Event())
    _wait_advisor(desktop_advisor)
    desktop_advisor.consult(scope=(2,), goal='Save file', steering=[], trace=[], live=False, controls=('hotkey',),
                            images=[('win', 'image/jpeg', 'd2')], cancel=Event())
    _wait_advisor(desktop_advisor)
    desktop_stats = desktop_advisor.close()
    assert desktop_stats['error'] is None
    verify_calls = [c for c in desktop_calls if c['tool']['name'] == 'verify_effect']
    assert len(verify_calls) == 1
    assert desktop_stats['progress']['credited_count'] == 1
    assert desktop_stats['progress']['confirmed_results'] == [
        {'index': 2, 'milestone': 'document saved', 'evidence': 'status bar shows Saved'}
    ]


def _route_view(seed: int) -> RouteView:
    pixels = np.random.default_rng(seed).integers(0, 256, (180, 320, 3), dtype=np.uint8)
    return RouteView.capture(pixels, dict(movement_ms=[('w', 0, 400)], relative_counts=(0, 0)))


def test_full_400_enum_matrix_has_zero_non_route_leaks_and_keeps_self_check_out_of_passages():
    """Exhaustively verify all 400 (effect x goal_progress x affected_subject x human x return_goal) combinations."""
    views = _route_view(13), _route_view(32)
    leaks = []
    for effect, direction, subject, human, revisit in product(
        ('crossed', 'view_only', 'verified_action', 'objective_changed'),
        get_args(GoalProgress),
        get_args(AffectedSubject),
        (False, True),
        (False, True),
    ):
        now = [0.0]
        ledger = ProgressLedger(
            30,
            clock=lambda: now[0],
            prior_landmarks=('B',) if revisit else (),
            return_landmark='B' if revisit else None,
        )
        ledger.routes = RouteMemory()
        mission = MissionEvidence(TrackedObjective(title='Proceed', step='Reach gate', marker='current'))
        story = Strategy()
        inputs = [] if human else ['w'] if effect in ('crossed', 'view_only') else ['interact']
        player = (
            dict(incomplete=False, frame_ms=2000, through_ms=2000, actions=[
                dict(control='w', duration_ms=400, at_ms=1600, continued=False, held=False),
            ])
            if human else None
        )
        ledger.observe(1, 1, ('before', 'image/jpeg', 'abc'), (), True, route=views[0])
        now[0] = 10.0
        pair = ledger.observe(1, 2, ('after', 'image/jpeg', 'def'), inputs, True, route=views[1], player_actions=player)
        mission.observe(2, inputs, player, assisted=human)
        ledger.record(
            pair,
            EffectReview(
                effect=effect, goal_progress=direction, affected_subject=subject,
                place='B', revisit=-1 if revisit else None, evidence='visible change',
                milestone='requested result', limitation='', note='',
            ),
        )
        ev = ledger.history[-1]
        mission.record(ev, None)
        state = mission.snapshot()
        story.remember(ledger.report())
        now[0] = 30.0
        row = dict(
            effect=effect, direction=direction, subject=subject, player=human, return_goal=revisit,
            credited=ev['credited'], timer_expired=ledger.is_set(),
            observed=ev.get('observed_passage', False), stored=ledger.recorded_routes,
            passages=len(ledger.passages), traversals=len(state.traversals),
            path=bool(state.path), approaches=len(state.approaches),
            returned=ledger.returned, strategy_places=list(story.places),
            strategy_objectives=len(story.objectives), confirmed_results=len(ledger.results),
        )
        if effect in ('crossed', 'view_only') and subject != 'route_or_stage':
            if any(row[k] for k in (
                'credited', 'observed', 'stored', 'passages', 'traversals',
                'path', 'approaches', 'returned', 'strategy_places',
            )):
                leaks.append(row)
        if effect == 'objective_changed' and direction == 'matches_requested_check' and subject == 'self_only':
            assert row['credited'] is True and row['timer_expired'] is False
            assert row['confirmed_results'] == 1 and row['strategy_objectives'] == 1
            assert row['passages'] == 0 and row['strategy_places'] == [] and row['stored'] == 0
        assert ev.get('credit_denied') == ledger.context()['transitions'][-1].get('credit_denied')
        assert ev.get('credit_denied') == state.outcomes[-1].get('credit_denied')

    assert leaks == []


def test_player_guided_view_only_requires_route_subject_and_real_visual_change():
    """Player-assisted view_only records route only on route_or_stage + changed frame; never on camera/unclear/static."""
    views = _route_view(7), _route_view(9)
    player = dict(incomplete=False, frame_ms=2000, through_ms=2000, actions=[
        dict(control='w', duration_ms=400, at_ms=1600, continued=False, held=False),
    ])

    static_ledger = ProgressLedger(30)
    static_ledger.routes = RouteMemory()
    static_ledger.observe(1, 1, ('v', 'image/jpeg', 'same-frame'), (), True, route=views[0])
    static_pair = static_ledger.observe(1, 2, ('v', 'image/jpeg', 'same-frame'), (), True, route=views[1], player_actions=player)
    static_ledger.record(
        static_pair,
        EffectReview(
            place='B', revisit=None, effect='view_only',
            goal_progress='neutral', affected_subject='route_or_stage',
            limitation='', evidence='identical frame', milestone='', note='',
        ),
    )
    assert 'observed_passage' not in static_ledger.history[-1]
    assert static_ledger.report()['recorded_routes'] == 0

    now = [0.0]
    ledger = ProgressLedger(30, clock=lambda: now[0])
    ledger.routes = RouteMemory()
    mission = MissionEvidence(None)
    ledger.observe(1, 1, ('v', 'image/jpeg', 'frame-a'), (), True, route=views[0])
    now[0] = 10.0
    pair = ledger.observe(1, 2, ('v', 'image/jpeg', 'frame-b'), (), True, route=views[1], player_actions=player)
    mission.observe(2, (), player, assisted=True)
    ledger.record(
        pair,
        EffectReview(
            place='courtyard', revisit=None, effect='view_only',
            goal_progress='neutral', affected_subject='route_or_stage',
            limitation='', evidence='player walked into courtyard', milestone='', note='',
        ),
    )
    ev = ledger.history[-1]
    mission.record(ev, None)
    assert ev['credited'] is False and ev['observed_passage'] is True
    assert ledger.report()['recorded_routes'] == 1
    assert mission.snapshot().path is not None
    now[0] = 30.0
    assert ledger.is_set() is True
