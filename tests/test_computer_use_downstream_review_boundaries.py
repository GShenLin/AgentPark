"""Offline regressions for full-episode loss evidence, next-review/planner dedup, ties, missing frame, and archive validation."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from threading import Event
from types import SimpleNamespace as NS

from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.learning.archive import Archive, Journal, write_record
from src.computer_use.fast_actor.learning.attempt_input_evidence import (
    resolve_loss_evidence_clip,
    summarize_loss_input_evidence,
)
from src.computer_use.fast_actor.learning.contracts import Debrief, LearningOptions, Stage, TerminalEvidence
from src.computer_use.fast_actor.learning.frame_input_evidence import format_frame_input_label, frame_input_states
from src.computer_use.fast_actor.learning.navigation import Navigator
from src.computer_use.fast_actor.learning.planning import Plan
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.review import Assessment, timing
from src.computer_use.fast_actor.learning.strategy import Lesson, Strategy
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlTransportError
from tests.test_computer_use_review_evidence import _assessment_payload


def _sample(frame: int, ms: int, *, policy: int = 34, segment: int = 1,
            level: float | None = 1.0, loss: Loss | None = None) -> Sample:
    return Sample(frame, ms, policy, b'\xff\xd8\xff\xd9', level, loss, Motion(), segment)


def _edge(ms: int, key: str, down: bool, *, policy: int = 34, transferred: bool = False) -> Edge:
    return Edge(ms, policy, key, down, 0, 0, transferred=transferred, origin='keys')


def _real_episode_with_cropped_window(*, true_overflow: bool = False) -> Episode:
    """Real Episode (no Episode.clip override): >30s rolling frames, full retained edges starting before first_ms."""
    loss_1 = Loss(frame=7829, at_ms=143931, confirmed_ms=143983, before=0.725, after=0.6125)
    loss_2 = Loss(frame=7912, at_ms=145349, confirmed_ms=145484, before=0.4625, after=0.1875)
    res = NS(name='hp', min_loss=0.05, check=lambda *_: None)
    ep = Episode((64, 64), res, (), frozenset(), ['a', 'w', 's', 'd', 'mouse_right'])
    ep.frames.extend((
        _sample(6848, 125282, policy=30, segment=190, level=1.0),
        _sample(7582, 139485, policy=34, segment=206, level=0.85),
        _sample(7790, 143233, policy=34, segment=213, level=0.725),
        _sample(7829, 143931, policy=34, segment=214, level=0.6125, loss=loss_1),
        _sample(7912, 145349, policy=34, segment=216, level=0.1875, loss=loss_2),
        _sample(8374, 154083, policy=36, segment=220, level=0.0),
    ))
    ep.edges.extend((
        _edge(87000, 'd', True, policy=20), _edge(87300, 'd', False, policy=20),
        _edge(128000, 's', True, policy=31), _edge(128501, 's', False, policy=31),
        _edge(138028, 'w', True, policy=34), _edge(138218, 'a', True, policy=34),
        _edge(139926, 'a', False, policy=34), _edge(139939, 'w', False, policy=34),
        _edge(145537, 's', True, policy=34), _edge(145799, 's', False, policy=34),
        _edge(146337, 'mouse_right', True, policy=35), _edge(146500, 'mouse_right', False, policy=35),
    ))
    ep.inputs_truncated = true_overflow
    return ep


def _debrief_assessment(claim: str, evidence_frame: int = 8374) -> Assessment:
    payload = _assessment_payload(evidence_frame=evidence_frame)
    payload['evidence'] = ('prefix ' * 12) + claim + (' tail' * 25)
    payload['terminal_evidence'] = dict(
        state='visible_defeat', source='displayed_frame', frame=evidence_frame, visible_fact='defeat shown',
    )
    return Assessment.model_validate(payload)


def test_real_episode_clip_30s_crop_recovers_full_edges_while_true_overflow_and_mismatch_stay_unknown(tmp_path):
    ep = _real_episode_with_cropped_window(true_overflow=False)
    real_clip = ep.clip()
    # Episode.clip() contract is untouched: still cropped to >= first_ms with clip.inputs_truncated=True.
    assert real_clip.inputs_truncated is True
    assert len(real_clip.inputs) < len(ep.edges) and ep.inputs_truncated is False

    claim = '持续a+w按住'
    assessment = _debrief_assessment(claim)
    client = NS(structured_review=lambda *a, **kw: assessment)

    strat = Strategy()
    strat.number = 199
    report = strat.learn(
        episode=ep, result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='defeat boss', client=client, cancel=Event(),
    )
    assert report['status'] == 'reviewed' and strat.number == 200
    ev = strat.lessons[-1].input_evidence
    assert ev is not None and ev.attempt_id == 200 and ev.inputs_truncated is False
    assert [(f.frame, f.status, f.policy, f.idle_ms, f.next_press, f.next_delay_ms) for f in ev.losses] == [
        (7829, 'released', 34, 3992, 's', 1606),
        (7912, 'released', 34, 5410, 's', 188),
    ]

    # Round-trip via temporary Archive preserves identical released facts in both Actor prompts.
    arc = Archive(tmp_path / 'bindings', 'r200-crop')
    arc.save(strat)
    restored = Strategy()
    arc.restore(restored)
    for replanned in (False, True):
        prompt = restored.visual_prompt([], replanned=replanned)
        assert prompt.count(claim) == 1
        ctx = json.loads(prompt[prompt.index('{'):])
        losses = ctx['prior_stage']['input_evidence']['losses']
        assert [x['idle_ms'] for x in losses] == [3992, 5410]
        assert all(x['status'] == 'released' and x['last_release_ms'] == 139939 for x in losses)

    # Opposing case A: true ring-buffer overflow (episode.inputs_truncated=True) MUST stay unknown.
    ep_overflow = _real_episode_with_cropped_window(true_overflow=True)
    strat_ov = Strategy()
    strat_ov.learn(
        episode=ep_overflow, result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='defeat boss', client=client, cancel=Event(),
    )
    ov_ev = strat_ov.lessons[-1].input_evidence
    assert ov_ev.inputs_truncated is True
    assert all(f.status == 'unknown' and 'inputs_truncated' in f.unknown_reasons and f.idle_ms is None for f in ov_ev.losses)

    # Opposing case B: mismatched fragment (clip.inputs != episode.edges >= first_ms) MUST NOT substitute edges.
    mismatched_clip = replace(real_clip, inputs=real_clip.inputs[:-1])
    resolved = resolve_loss_evidence_clip(mismatched_clip, tuple(ep.edges), False)
    assert resolved is mismatched_clip and resolved.inputs_truncated is True

    # Opposing case C: unattributed pre-crop transfer stays unknown even with full edges.
    ep_xfer = _real_episode_with_cropped_window(true_overflow=False)
    ep_xfer.edges.appendleft(_edge(80000, 'q', True, policy=15))
    ep_xfer.edges.insert(1, _edge(80500, 'q', False, policy=15, transferred=True))
    strat_x = Strategy()
    strat_x.learn(
        episode=ep_xfer, result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='defeat boss', client=client, cancel=Event(),
    )
    assert all(f.status == 'unknown' and 'transferred_to_player' in f.unknown_reasons for f in strat_x.lessons[-1].input_evidence.losses)


def test_next_round_review_compact_retry_and_navigator_context_dedup_and_facts():
    claim = '持续a+w按住'
    assessment = _debrief_assessment(claim)
    debrief = Debrief.model_validate(assessment.model_dump(exclude={'renewal', 'strikes', 'false_alarms', 'counter_proposals'}))
    legacy_plan = Plan(
        anchor=debrief.evidence[:150], confidence='partial', rejected_path='',
        next_stage=debrief.plan, later=['alt'], decisive_evidence=debrief.evidence,
    )

    # Build a next-round episode with enough frames/segments/losses that 18-frame initial exceeds 10-frame compact retry.
    next_ep = Episode((64, 64), NS(name='hp', min_loss=0.05, check=lambda *_: None), (), frozenset(), ['w'])
    next_ep.frames.extend(
        _sample(
            100 + i, 1000 + i * 250, policy=1, segment=1 + i // 10,
            level=0.7 if i == 12 else 0.4 if i == 22 else 1.0,
            loss=Loss(112, 4000, 4050, 1.0, 0.7) if i == 12 else Loss(122, 6500, 6550, 0.7, 0.4) if i == 22 else None,
        )
        for i in range(30)
    )

    def _capture_next_review(strat: Strategy):
        seen = []

        def respond(name, *a, **kw):
            text = kw['prompt_text']
            seen.append((len(kw['images']), text.count(claim), json.loads(text)))
            if len(seen) == 1:
                raise CurlTransportError('simulated timeout', curl_exit_code=28)
            raise RuntimeError('stop_after_retry')

        with pytest.raises(RuntimeError, match='stop_after_retry'):
            strat.learn(
                episode=next_ep, result=NS(status='blocked', trace=[], turn_timings=[]),
                assistance={}, options=LearningOptions(), goal='goal',
                client=NS(structured_review=respond), cancel=Event(),
            )
        assert len(seen) == 2 and seen[0][0] > seen[1][0]
        return seen

    # 1. Legacy archive: next-round review (both passes) AND Navigator snapshot have claim count == 1 and no fabricated facts.
    legacy = Strategy()
    legacy.number = 200
    legacy.lessons.append(Lesson(200, debrief, ()))
    legacy.plan = legacy_plan
    for _frames, count, obj in _capture_next_review(legacy):
        assert count == 1
        assert 'anchor' not in obj['revised_route'] and 'decisive_evidence' not in obj['revised_route']
        assert 'input_evidence' not in obj['prior_stage']

    nav_legacy = Navigator(None, Event(), 'goal', legacy)
    snap_legacy = json.loads(nav_legacy._build_snapshot([], [], '', raw_questions={}, facts=None, incident=None, location=None).prompt_text)
    assert json.dumps(snap_legacy, ensure_ascii=False).count(claim) == 1
    assert 'input_evidence' not in snap_legacy['plan']
    assert snap_legacy['plan']['input_facts_status'] == 'unverified'

    # 2. Newly learned round: next-round review (both passes) AND Navigator snapshot have claim count == 1 + attempt 200 facts.
    learned = Strategy()
    learned.number = 199
    learned.learn(
        episode=_real_episode_with_cropped_window(true_overflow=False),
        result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='goal',
        client=NS(structured_review=lambda *a, **kw: assessment), cancel=Event(),
    )
    for _frames, count, obj in _capture_next_review(learned):
        assert count == 1
        assert 'decisive_evidence' not in obj['revised_route']
        assert obj['prior_stage']['input_evidence']['attempt_id'] == 200

    nav_learned = Navigator(None, Event(), 'goal', learned)
    snap_learned = json.loads(nav_learned._build_snapshot([], [], '', raw_questions={}, facts=None, incident=None, location=None).prompt_text)
    assert json.dumps(snap_learned, ensure_ascii=False).count(claim) == 1
    assert snap_learned['plan']['input_evidence']['attempt_id'] == 200
    assert [x['idle_ms'] for x in snap_learned['plan']['input_evidence']['losses']] == [3992, 5410]

    # Once replanned=True, superseded plan (and its attached historical evidence) never flows back.
    nav_learned.replanned = True
    snap_replanned = json.loads(nav_learned._build_snapshot([], [], '', raw_questions={}, facts=None, incident=None, location=None).prompt_text)
    assert 'plan' not in snap_replanned

    # Distinct independent Plan keeps its own anchor/decisive_evidence and does not misattach latest lesson's facts.
    learned.plan = Plan(
        anchor='west bridge', confidence='matched', rejected_path='east gate locked',
        next_stage=debrief.plan, later=[], decisive_evidence='independent patrol verified west bridge open',
    )
    nav_indep = Navigator(None, Event(), 'goal', learned)
    snap_indep = json.loads(nav_indep._build_snapshot([], [], '', raw_questions={}, facts=None, incident=None, location=None).prompt_text)
    assert snap_indep['plan']['anchor'] == 'west bridge'
    assert snap_indep['plan']['decisive_evidence'] == 'independent patrol verified west bridge open'
    assert 'input_evidence' not in snap_indep['plan']


def test_missing_onset_frame_policy_same_ms_next_tie_and_atomic_lesson_number(monkeypatch):
    # 1. Missing onset frame F20 (only F21@200ms policy 78 exists) -> MUST NOT borrow policy 78.
    loss = Loss(20, 200, 220, 1.0, 0.7)
    missing_clip = Clip(
        (_sample(10, 100, policy=6), _sample(21, 200, policy=78), _sample(22, 220, policy=8, loss=loss)),
        (), (), (),
    )
    assert summarize_loss_input_evidence(missing_clip, attempt_id=6).losses[0].policy is None

    # 2. Same-ms next_press tie preserves original raw edge order (not alphabetical) and expresses tie explicitly.
    series = (_sample(10, 100, policy=6), _sample(20, 200, policy=7), _sample(22, 220, policy=8, loss=loss), _sample(40, 400, policy=9))
    for holding in (False, True):
        for first, second in (('z', 'a'), ('a', 'z')):
            seq = ((_edge(110, 'v', True, policy=7),) if holding else ()) + (
                _edge(260, first, True, policy=7), _edge(260, second, True, policy=7),
                _edge(280, first, False, policy=7), _edge(290, second, False, policy=7),
            ) + ((_edge(320, 'v', False, policy=7),) if holding else ())
            clip = Clip(series, seq, (), ())
            fact = summarize_loss_input_evidence(clip, attempt_id=6).losses[0]
            row = frame_input_states(clip, series[1:2])[0]
            assert timing(clip)[0]['next_press'] == first
            assert fact.next_press == first and fact.next_press_ms == 260 and fact.next_press_keys == [first, second]
            if not holding:
                assert row['next_press'] == first and row['next_press_keys'] == [first, second]
                assert f'next={first}+{second}@260' in format_frame_input_label(row)

    # 3. Failure in summarize_loss_input_evidence must NOT advance strategy.number before Lesson commit.
    strat = Strategy()
    strat.number = 10
    monkeypatch.setattr(
        'src.computer_use.fast_actor.learning.strategy.summarize_loss_input_evidence',
        lambda *a, **kw: (_ for _ in ()).throw(ValueError('synthetic summary error')),
    )
    with pytest.raises(ValueError, match='synthetic summary error'):
        strat.learn(
            episode=_real_episode_with_cropped_window(true_overflow=False),
            result=NS(status='blocked', trace=[], turn_timings=[]),
            assistance={}, options=LearningOptions(), goal='goal',
            client=NS(structured_review=lambda *a, **kw: _debrief_assessment('claim')), cancel=Event(),
        )
    assert strat.number == 10 and len(strat.lessons) == 0


def test_archive_rejects_all_seven_contradictory_input_evidence_cases_and_keeps_legacy(tmp_path):
    strat = Strategy()
    strat.number = 199
    strat.learn(
        episode=_real_episode_with_cropped_window(true_overflow=False),
        result=NS(status='blocked', trace=[], turn_timings=[]),
        assistance={}, options=LearningOptions(), goal='goal',
        client=NS(structured_review=lambda *a, **kw: _debrief_assessment('claim')), cancel=Event(),
    )
    arc = Archive(tmp_path / 'bindings', 'validation-app')
    arc.save(strat)
    good = json.loads(arc.path.read_text(encoding='utf-8'))

    contradictions = {
        'held_and_idle': ({}, dict(status='held', held=['w'], held_since={'w': 143000})),
        'released_but_held_since': ({}, dict(held_since={'z': 142000})),
        'truncated_released_with_idle': (dict(inputs_truncated=True), {}),
        'confirmation_before_loss': ({}, dict(confirmed_ms=1)),
        'last_release_disagrees_with_recent': ({}, dict(last_release_ms=139930, idle_ms=4001)),
        'release_in_future': ({}, dict(last_release_ms=151000, idle_ms=None)),
        'held_since_future': ({}, dict(status='held', held=['w'], held_since={'w': 150000}, idle_ms=None)),
        'unknown_with_idle': ({}, dict(status='unknown', unknown_reasons=['missing_up'])),
        'wrong_round': (dict(attempt_id=201), {}),
    }
    for name, (outer, inner) in contradictions.items():
        doc = deepcopy(good)
        doc['input_evidence'][0].update(outer)
        doc['input_evidence'][0]['losses'][0].update(inner)
        arc.path.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        with pytest.raises(ValidationError, match='.'):
            arc.restore(Strategy()), name

    # Legacy archive without input_evidence still restores cleanly without mutating disk.
    legacy_doc = deepcopy(good)
    legacy_doc.pop('input_evidence', None)
    raw = json.dumps(legacy_doc, ensure_ascii=False).encode('utf-8')
    arc.path.write_bytes(raw)
    restored = Strategy()
    arc.restore(restored)
    assert arc.path.read_bytes() == raw
    assert restored.number == 200 and restored.lessons[-1].input_evidence is None
