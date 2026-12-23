"""Offline regression tests for cross-round loss input evidence, prompt dedup, and archive attribution."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.archive import Archive, Journal, write_record
from src.computer_use.fast_actor.learning.attempt_input_evidence import (
    AttemptInputEvidence,
    LossInputFact,
    summarize_loss_input_evidence,
)
from src.computer_use.fast_actor.learning.contracts import Debrief, LearningOptions, Prerequisite, Stage, TerminalEvidence
from src.computer_use.fast_actor.learning.planning import Plan
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.strategy import Lesson, Strategy
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_review_evidence import _assessment_payload


def _sample(frame: int, ms: int, *, policy: int = 1, segment: int = 1,
            level: float | None = 1.0, loss: Loss | None = None) -> Sample:
    return Sample(frame, ms, policy, b'\xff\xd8\xff\xd9', level, loss, Motion(), segment)


def _edge(ms: int, key: str, down: bool, *, policy: int = 1,
          transferred: bool = False, dx: int = 0, dy: int = 0) -> Edge:
    return Edge(ms, policy, key, down, dx, dy, transferred=transferred, origin='keys')


def _extract_prompt_context(prompt: str) -> dict:
    start = prompt.index('{')
    return json.loads(prompt[start:])


def _stub_learn_client(assessment: dict) -> OpenAIResponsesFastVisionClient:
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)
    client.last_structured_review = None

    def fake_request(*, instructions, tool, prompt_text, images, cancel):
        if tool['name'] == 'identify_meter':
            return json.dumps(dict(player_bar=None, evidence='synthetic meter not needed'))
        return json.dumps(assessment, ensure_ascii=False)

    client._request_function = fake_request
    return client


def _episode_for_clip(clip: Clip, controls=('a', 'w', 's', 'd', 'shift', 'r', 'mouse_right')) -> Episode:
    res = NS(name='hp', min_loss=0.05, check=lambda *_: None) if clip.losses else None
    ep = Episode((64, 64), res, (), frozenset(), list(controls))
    ep.frames.extend(clip.samples)
    ep.edges.extend(clip.inputs)
    ep.inputs_truncated = clip.inputs_truncated
    ep.clip = lambda *a, **kw: clip  # type: ignore[method-assign]
    return ep


def _r200_synthetic_clip() -> Clip:
    loss_1 = Loss(frame=7829, at_ms=143931, confirmed_ms=143983, before=0.725, after=0.6125)
    loss_2 = Loss(frame=7912, at_ms=145349, confirmed_ms=145484, before=0.4625, after=0.1875)
    samples = (
        _sample(7582, 139485, policy=34, segment=206, level=0.85),
        _sample(7790, 143233, policy=34, segment=213, level=0.725),
        _sample(7807, 143548, policy=34, segment=214, level=0.725),
        _sample(7829, 143931, policy=34, segment=214, level=0.6125, loss=loss_1),
        _sample(7912, 145349, policy=34, segment=216, level=0.1875, loss=loss_2),
        _sample(7924, 145610, policy=34, segment=216, level=0.1875),
        _sample(8374, 154083, policy=36, segment=220, level=0.0),
    )
    edges = (
        _edge(138028, 'w', True, policy=34), _edge(138218, 'a', True, policy=34),
        _edge(139926, 'a', False, policy=34), _edge(139939, 'w', False, policy=34),
        _edge(145537, 's', True, policy=34), _edge(145799, 's', False, policy=34),
        _edge(146337, 'mouse_right', True, policy=35), _edge(146500, 'mouse_right', False, policy=35),
    )
    return Clip(samples, edges, (), ())


def test_r200_learn_archive_restore_and_both_prompts_carry_real_loss_evidence(tmp_path):
    clip = _r200_synthetic_clip()
    claim = '持续a+w按住'
    assessment = _assessment_payload(evidence_frame=8374)
    assessment['evidence'] = f'7790-7807靠近目标，{claim}；7829与7912先后掉血，8374确认失败。'
    assessment['hypothesis'] = f'误以为{claim}导致未防御。'
    assessment['change'] = '停步后单次试探防御'
    assessment['terminal_evidence'] = dict(
        state='visible_defeat', source='displayed_frame', frame=8374,
        visible_fact='8374显示明确失败画面。',
    )

    strategy = Strategy()
    report = strategy.learn(
        episode=_episode_for_clip(clip),
        result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={},
        options=LearningOptions(),
        goal='defeat boss',
        client=_stub_learn_client(assessment),
        cancel=Event(),
    )
    assert report['status'] == 'reviewed'

    # Original debrief, terminal fact, plan, and change stay intact and auditable (never rewritten).
    lesson = strategy.lessons[-1]
    assert lesson.number == 1
    assert claim in lesson.debrief.evidence
    assert lesson.debrief.terminal_evidence.frame == 8374
    assert lesson.debrief.change == '停步后单次试探防御'
    assert claim not in strategy.plan.anchor

    def _check_prompts(target: Strategy):
        for replanned in (False, True):
            prompt = target.visual_prompt([], replanned=replanned)
            assert prompt.count(claim) == 1
            ctx = _extract_prompt_context(prompt)
            prior = ctx['prior_stage']
            assert prior['id'] == 1
            assert prior['terminal_evidence']['frame'] == 8374
            ev = prior['input_evidence']
            assert ev['attempt_id'] == 1
            assert [item['frame'] for item in ev['losses']] == [7829, 7912]
            first, second = ev['losses']
            assert second['at_ms'] - first['at_ms'] == 1418
            assert first['policy'] == 34 and first['status'] == 'released' and first['held'] == []
            assert first['last_release_ms'] == 139939 and first['idle_ms'] == 3992
            assert first['recent_releases'] == [['a', 139926], ['w', 139939]]
            assert first['next_press'] == 's' and first['next_press_ms'] == 145537 and first['next_delay_ms'] == 1606
            assert second['policy'] == 34 and second['status'] == 'released' and second['held'] == []
            assert second['last_release_ms'] == 139939 and second['idle_ms'] == 5410
            assert second['next_press'] == 's' and second['next_press_ms'] == 145537 and second['next_delay_ms'] == 188
            if not replanned:
                assert 'decisive_evidence' not in ctx['revised_route']
                assert ctx['revised_route']['next_stage']['objective'] == assessment['plan']['objective']
            else:
                assert 'revised_route' not in ctx

    _check_prompts(strategy)

    # Cross-task archive save & restore keeps identical round attribution and prompt facts.
    archive = Archive(tmp_path / 'bindings', 'demo-app')
    archive.save(strategy)
    restored = Strategy()
    archive.restore(restored)
    _check_prompts(restored)


def test_held_idle_and_uncertain_loss_evidence_never_guesses():
    # 1. Confirmed held at loss + subsequent next_press.
    held_clip = Clip(
        (_sample(10, 1000, policy=5), _sample(20, 2000, policy=5, level=0.6, loss=Loss(20, 2000, 2040, 1.0, 0.6)),
         _sample(30, 3000, policy=5, level=0.6)),
        (_edge(1100, 'w', True, policy=5), _edge(1200, 'a', True, policy=5),
         _edge(2400, 'mouse_right', True, policy=5), _edge(2600, 'mouse_right', False, policy=5),
         _edge(2900, 'a', False, policy=5), _edge(2950, 'w', False, policy=5)),
        (), (),
    )
    held_ev = summarize_loss_input_evidence(held_clip, attempt_id=3)
    assert len(held_ev.losses) == 1
    row = held_ev.losses[0]
    assert row.status == 'held' and row.held == ['a', 'w'] and row.held_since == {'a': 1200, 'w': 1100}
    assert row.policy == 5 and row.idle_ms is None
    assert row.next_press == 'mouse_right' and row.next_press_ms == 2400 and row.next_delay_ms == 400

    # 2. Confirmed idle gap + exact-ms camera_pan (never mistaken for held key, and not asserted between bucket impulses).
    idle_cam_clip = Clip(
        (_sample(10, 1000, policy=6), _sample(20, 2600, policy=6, level=0.5, loss=Loss(20, 2600, 2650, 1.0, 0.5)),
         _sample(30, 3500, policy=6, level=0.5)),
        (_edge(1100, 'w', True, policy=6), _edge(1500, 'w', False, policy=6),
         _edge(2600, 'move_relative', False, policy=6, dx=40),
         _edge(3200, 'd', True, policy=6), _edge(3400, 'd', False, policy=6)),
        (), (),
    )
    idle_row = summarize_loss_input_evidence(idle_cam_clip, attempt_id=4).losses[0]
    assert idle_row.status == 'released' and idle_row.held == [] and idle_row.camera_pan is True
    assert idle_row.last_release_ms == 1500 and idle_row.idle_ms == 1100
    assert idle_row.next_press == 'd' and idle_row.next_delay_ms == 600

    # Two camera impulses inside one 500ms bucket (2550 & 2650) do NOT assert camera_pan on intermediate 2600ms loss.
    bucket_cam_clip = Clip(
        (_sample(10, 1000, policy=6), _sample(20, 2600, policy=6, level=0.5, loss=Loss(20, 2600, 2650, 1.0, 0.5))),
        (_edge(2550, 'move_relative', False, policy=6, dx=40), _edge(2650, 'move_relative', False, policy=6, dx=30)),
        (), (),
    )
    assert summarize_loss_input_evidence(bucket_cam_clip, attempt_id=4).losses[0].camera_pan is False

    # 3. Uncertain cases: inputs_truncated, missing_down, missing_up, same_ms_edge, unattributed transfer, player_incomplete.
    loss_at_2000 = Loss(20, 2000, 2040, 1.0, 0.7)
    base_samples = (_sample(10, 1000, policy=7), _sample(20, 2000, policy=7, level=0.7, loss=loss_at_2000))

    cases = [
        ('inputs_truncated', Clip(base_samples, (_edge(1100, 'w', True), _edge(1500, 'w', False)), (), (), inputs_truncated=True)),
        ('missing_down', Clip(base_samples, (_edge(2500, 'w', False),), (), ())),
        ('missing_up', Clip(base_samples, (_edge(1500, 'w', True),), (), ())),
        ('same_ms_edge', Clip(base_samples, (_edge(1500, 'w', True), _edge(2000, 'w', False)), (), ())),
        ('transferred_to_player', Clip(base_samples, (_edge(1100, 'w', True), _edge(1500, 'w', False, transferred=True)), (), ())),
        ('player_incomplete', Clip(
            base_samples, (), (), (),
            player_actions=dict(source='player', from_ms=0, through_ms=1800, frame_ms=2000, incomplete=False, omitted=0, actions=[]),
        )),
    ]
    for expected_reason, clip_case in cases:
        fact = summarize_loss_input_evidence(clip_case, attempt_id=5).losses[0]
        assert fact.status == 'unknown', expected_reason
        assert expected_reason in fact.unknown_reasons
        assert fact.idle_ms is None

    # Accounted transfer with complete player_actions reports player_held cleanly.
    accounted_clip = Clip(
        base_samples,
        (_edge(1100, 'w', True), _edge(1500, 'w', False, transferred=True)),
        (), (),
        player_actions=dict(
            source='player', from_ms=0, through_ms=2500, frame_ms=2500, incomplete=False, omitted=0,
            actions=[dict(control='w', at_ms=1490, duration_ms=800, continued=False, held=False)],
        ),
    )
    accounted = summarize_loss_input_evidence(accounted_clip, attempt_id=6).losses[0]
    assert accounted.status == 'released' and accounted.held == [] and accounted.player_held == ['w']


def test_legacy_archive_cross_round_switching_and_attribution_guards(tmp_path):
    # 1. Legacy archive without input_evidence AND with legacy triplicated plan.anchor/decisive_evidence.
    long_ev = ('x' * 70) + '持续a+w按住' + ('y' * 100)
    assert len(long_ev) > 150
    legacy_debrief = Debrief(
        outcome='defeat', evidence_frame=8374, evidence=long_ev, hypothesis='old hypothesis',
        uncertainty='old uncertainty', encounters=[], change='test guard',
        plan=Stage(objective='obj', tactic='tac', verify='ver', abandon_if='abn'),
        designs=[], public_question=None, resume=True,
        terminal_evidence=TerminalEvidence(
            state='visible_defeat', source='displayed_frame', frame=8374, visible_fact='defeat shown',
        ),
    )
    legacy_plan = Plan(
        anchor=long_ev[:150], confidence='partial', rejected_path='',
        next_stage=legacy_debrief.plan, later=[], decisive_evidence=long_ev,
    )
    legacy_arc = Archive(tmp_path / 'legacy' / 'bindings', 'legacy-app')
    legacy_journal = Journal(
        application='legacy-app', latest=200, plan=legacy_plan,
        reviews=[legacy_debrief], references=[],
    )
    write_record(legacy_arc.path, legacy_journal)
    raw_before = legacy_arc.path.read_bytes()

    restored = Strategy()
    legacy_arc.restore(restored)
    assert legacy_arc.path.read_bytes() == raw_before  # never mutates historical file on disk
    for replanned in (False, True):
        prompt = restored.visual_prompt([], replanned=replanned)
        assert prompt.count('持续a+w按住') == 1
        ctx = _extract_prompt_context(prompt)
        assert 'input_evidence' not in ctx['prior_stage']  # never fabricates missing legacy evidence
        assert ctx['prior_stage']['terminal_evidence']['frame'] == 8374

    # 2. Mismatched / duplicate attempt_id attribution is rejected or isolated.
    ev_round_1 = AttemptInputEvidence(
        attempt_id=1,
        losses=[LossInputFact(frame=10, at_ms=500, confirmed_ms=540, before=1.0, after=0.7, status='released', held=[])],
    )
    mismatched_lesson = Lesson(2, legacy_debrief, (), input_evidence=ev_round_1)
    assert 'input_evidence' not in mismatched_lesson.reminder()

    with pytest.raises(ValueError, match='unique attempt_id'):
        Journal(
            application='bad', latest=2, plan=None, reviews=[legacy_debrief],
            input_evidence=[ev_round_1, ev_round_1], references=[],
        )
    with pytest.raises(ValueError, match='unique attempt_id'):
        Journal(
            application='bad', latest=1, plan=None, reviews=[legacy_debrief],
            input_evidence=[AttemptInputEvidence(attempt_id=2, losses=ev_round_1.losses)], references=[],
        )

    # Stale attempt_id=199 in archive when latest review is 200 must never attach to lesson 200.
    stale_arc = Archive(tmp_path / 'stale' / 'bindings', 'stale-app')
    write_record(stale_arc.path, Journal(
        application='stale-app', latest=200, plan=legacy_plan, reviews=[legacy_debrief],
        input_evidence=[AttemptInputEvidence(attempt_id=199, losses=ev_round_1.losses)], references=[],
    ))
    stale_restored = Strategy()
    stale_arc.restore(stale_restored)
    assert stale_restored.lessons[-1].number == 200
    assert stale_restored.lessons[-1].input_evidence is None
    assert 'input_evidence' not in _extract_prompt_context(stale_restored.visual_prompt([]))['prior_stage']

    # 3. Cross-round switching: Round 1 (loss) -> Round 2 (no loss) -> Round 3 (held loss), across save/restore.
    strat = Strategy()
    arc = Archive(tmp_path / 'multi' / 'bindings', 'multi-app')
    # Round 1: R200-style released losses.
    a1 = _assessment_payload(evidence_frame=8374)
    a1['terminal_evidence'] = dict(state='visible_defeat', source='displayed_frame', frame=8374, visible_fact='defeat')
    strat.learn(
        episode=_episode_for_clip(_r200_synthetic_clip()),
        result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='goal',
        client=_stub_learn_client(a1), cancel=Event(),
    )
    assert _extract_prompt_context(strat.visual_prompt([]))['prior_stage']['input_evidence']['attempt_id'] == 1

    # Round 2: Voluntary release with NO losses -> Round 1's loss evidence must NOT bleed into Round 2.
    no_loss_clip = Clip((_sample(10, 100, policy=1), _sample(20, 200, policy=1)), (), (), ())
    a2 = _assessment_payload(evidence_frame=20)
    a2['outcome'] = 'voluntary_release'
    a2['terminal_evidence'] = dict(
        state='voluntary_release', source='displayed_frame', frame=20, visible_fact='voluntary pause',
    )
    strat.learn(
        episode=_episode_for_clip(no_loss_clip),
        result=NS(status='done', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='goal',
        client=_stub_learn_client(a2), cancel=Event(),
    )
    arc.save(strat)
    reloaded = Strategy()
    arc.restore(reloaded)
    for replanned in (False, True):
        prior = _extract_prompt_context(reloaded.visual_prompt([], replanned=replanned))['prior_stage']
        assert prior['id'] == 2 and 'input_evidence' not in prior
    assert reloaded.lessons[0].number == 1 and reloaded.lessons[0].input_evidence.attempt_id == 1

    # Round 3: Loss while holding 'w' -> Round 3 gets its own attempt_id=3 held evidence.
    held_loss_clip = Clip(
        (_sample(10, 100, policy=9), _sample(20, 300, policy=9, level=0.5, loss=Loss(20, 300, 340, 1.0, 0.5))),
        (_edge(150, 'w', True, policy=9), _edge(450, 'w', False, policy=9)),
        (), (),
    )
    a3 = _assessment_payload(evidence_frame=20)
    a3['terminal_evidence'] = dict(state='visible_defeat', source='displayed_frame', frame=20, visible_fact='defeat')
    reloaded.learn(
        episode=_episode_for_clip(held_loss_clip),
        result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='goal',
        client=_stub_learn_client(a3), cancel=Event(),
    )
    arc.save(reloaded)
    reloaded_3 = Strategy()
    arc.restore(reloaded_3)
    for replanned in (False, True):
        ev3 = _extract_prompt_context(reloaded_3.visual_prompt([], replanned=replanned))['prior_stage']['input_evidence']
        assert ev3['attempt_id'] == 3
        assert ev3['losses'][0]['status'] == 'held' and ev3['losses'][0]['held'] == ['w']


def test_distinct_plan_evidence_not_deleted_and_limitation_contract_preserved():
    debrief = Debrief(
        outcome='obstructed', evidence_frame=10,
        evidence='boss swept hallway at frame 10 with no clear opening ahead',
        hypothesis='route blocked', uncertainty='', encounters=[], change='try upper stairs',
        plan=Stage(objective='flank', tactic='take upper stairs', verify='reach courtyard', abandon_if='blocked'),
        designs=[], public_question=None, resume=True,
        terminal_evidence=TerminalEvidence(
            state='obstructed', source='displayed_frame', frame=10, visible_fact='gate sealed',
        ),
    )
    strat = Strategy()
    strat.number = 5
    strat.lessons.append(Lesson(5, debrief, ()))
    strat.prerequisites.append(Prerequisite(place='gate', limitation='requires pass', evidence='locked icon'))

    # Distinct anchor (even sharing opening word "boss"), distinct decisive_evidence, distinct rejected_path -> ALL kept!
    strat.plan = Plan(
        anchor='boss',
        confidence='matched',
        rejected_path='center gate collapsed',
        next_stage=debrief.plan,
        later=['alternate roof'],
        decisive_evidence='east upper path verified clear in prior patrol',
    )
    ctx = _extract_prompt_context(strat.visual_prompt([], replanned=False))
    rr = ctx['revised_route']
    assert rr['anchor'] == 'boss'
    assert rr['decisive_evidence'] == 'east upper path verified clear in prior patrol'
    assert rr['rejected_path'] == 'center gate collapsed'
    assert ctx['previous_requirements'] == [{'place': 'gate', 'limitation': 'requires pass', 'evidence': 'locked icon'}]

    # Verbatim rejected_path copy of debrief.evidence is deduplicated without harming prior_stage.evidence.
    strat.plan = Plan(
        anchor=debrief.evidence,
        confidence='partial',
        rejected_path=debrief.evidence,
        next_stage=debrief.plan,
        later=[],
        decisive_evidence=debrief.evidence,
    )
    prompt = strat.visual_prompt([], replanned=False)
    assert prompt.count(debrief.evidence) == 1
    ctx2 = _extract_prompt_context(prompt)
    assert 'anchor' not in ctx2['revised_route']
    assert 'decisive_evidence' not in ctx2['revised_route']
    assert 'rejected_path' not in ctx2['revised_route']
    assert ctx2['prior_stage']['evidence'] == debrief.evidence
