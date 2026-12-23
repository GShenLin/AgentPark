"""Regression tests for terminal evidence grounding, Actor-claim isolation, and memory admission."""
from __future__ import annotations

import json
import re
from threading import Event
from types import SimpleNamespace as NS

from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.learning.archive import Archive, Journal, write_record
from src.computer_use.fast_actor.learning.campaign import Campaign
from src.computer_use.fast_actor.learning.contracts import (
    Debrief,
    LearningOptions,
    Stage,
    TerminalEvidence,
    verify_debrief_memory_admission,
)
from src.computer_use.fast_actor.learning.cue_memory import EntryExample
from src.computer_use.fast_actor.learning.handoff_summary import summarize_review
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Episode, Sample
from src.computer_use.fast_actor.learning.review import Assessment, INSTRUCTIONS, evidence_constraints, review_episode
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.live_memory import LiveMemory
from src.computer_use.fast_actor.turn_control import RunCancellation
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.fast_actor.vision_schemas import live_instructions
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import ColorProbe, Presence
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.gauge import GaugeTrigger
from src.computer_use.realtime.policy import Box
from src.computer_use.realtime.resource_signal import Loss, Resource
from src.computer_use.realtime.trajectory import Motion


def _clip(frame_ids: list[int], *, loss_frames: list[int] = (), inputs: tuple[Edge, ...] = ()) -> Clip:
    losses = {
        fid: Loss(frame=fid, at_ms=fid * 20, confirmed_ms=fid * 20 + 40, before=0.45, after=0.2125)
        for fid in loss_frames
    }
    samples = tuple(
        Sample(
            frame=fid,
            ms=fid * 20,
            segment=1,
            jpeg=b'\xff\xd8\xff\xd9',
            level=0.2125 if fid in losses else 0.45,
            loss=losses.get(fid),
            motion=Motion((0.0, 0.0, 1.0), ()),
            policy=20,
        )
        for fid in frame_ids
    )
    return Clip(samples, inputs, (), (), movement_keys=frozenset({'w', 'a', 's', 'd'}))


def _stage() -> dict:
    return dict(
        objective='verify timing safely',
        tactic='test isolated response and observe feedback',
        verify='confirm clean visual response',
        abandon_if='repeated unblocked hits',
    )


def _assessment(
    *,
    outcome: str,
    evidence_frame: int,
    terminal_evidence: dict,
    resume: bool = True,
    change: str = 'adjust timing window by 60ms',
    basis: str = 'new_tactic',
) -> dict:
    return dict(
        outcome=outcome,
        evidence_frame=evidence_frame,
        terminal_evidence=terminal_evidence,
        evidence=f'frame {evidence_frame} observation',
        hypothesis='tactical timing needs refinement',
        uncertainty='partial occlusion during exchange',
        encounters=[],
        change=change,
        plan=_stage(),
        designs=[],
        public_question=None,
        resume=resume,
        renewal=dict(basis=basis, replaces=None, difference='isolated adjustment'),
        false_alarms=[],
        strikes=[],
        counter_proposals=[],
    )


def _episode_from_clip(clip: Clip, controls: tuple[str, ...] = ('w', 'mouse_right', 'q'), *, resource=None) -> Episode:
    if resource is None and clip.losses:
        resource = Resource(
            name='HP',
            bar=ColorProbe(region=Box(x=10, y=10, width=100, height=12), hue=0, pattern='left_bar'),
            marker=Presence(region=Box(x=120, y=10, width=16, height=12), hue=0, min_fraction=0.2),
        )
    ep = Episode((1280, 720), resource, (), frozenset(), list(controls))
    ep.clip = lambda *a, **kw: clip  # type: ignore[method-assign]
    return ep


def _entry_example(control: str = 'q') -> EntryExample:
    trigger = GaugeTrigger(
        region=Box(x=100, y=20, width=200, height=16),
        action=ActionChunk(steps=[ChunkAction(control=control, at_ms=0, duration_ms=120)], repeat=True),
    )
    return EntryExample(width=1280, height=720, source='attempt-1', drive=Drive(view='pan', keys=['w'], on_gauge=trigger))


def _fake_result(
    *,
    status: str = 'blocked',
    debrief_requested: bool = True,
    trace: list[str] | None = None,
    interrupt_reason: str | None = None,
):
    reflex = dict(debrief_requested=debrief_requested, visual_events=[], interrupted_policies=[], withheld_states=[])
    return NS(
        status=status,
        trace=trace if trace is not None else ['frame 3550 debrief: claimed defeat without visual proof'],
        interrupt_reason=interrupt_reason,
        turn_timings=[NS(reflex=reflex)],
    )


def test_visual_instructions_are_general_distinguish_end_states_and_avoid_game_or_hp_heuristics():
    prompt = live_instructions(learning=True)
    # Distinguishes visible defeat, voluntary release, and ambiguity without forcing continued inputs.
    assert 'voluntary release' in prompt.lower()
    assert 'ambiguous' in prompt.lower()
    assert 'current frame' in prompt.lower()
    assert 'never claim defeat' in prompt.lower()
    # No Chinese keywords, no fixed HP percentage rules, no game-specific combat-only lock-in.
    assert not re.search(r'[\u4e00-\u9fff]', prompt)
    assert '1% HP' not in prompt
    assert 'combat HUD bars are GONE' not in prompt
    assert 'guard/heal/fight' not in prompt

    # Strategy visual_prompt keeps prior-round defeat historical and preserves voluntary release.
    visual = Strategy().visual_prompt([])
    assert 'historical' in visual.lower()
    assert 'voluntary release' in visual.lower()
    assert not re.search(r'[\u4e00-\u9fff]', visual)

    # Review instructions explicitly forbid Actor claims from substituting for visual review evidence.
    assert 'untrusted_actor_stop_note' in INSTRUCTIONS
    assert 'terminal_evidence.state="visible_defeat"' in INSTRUCTIONS
    assert 'outcome="voluntary_release"' in INSTRUCTIONS
    assert 'ongoing_or_cutoff' in INSTRUCTIONS
    assert not re.search(r'[\u4e00-\u9fff]', INSTRUCTIONS)


def test_true_defeat_requires_displayed_frame_evidence_and_persists_cleanly(tmp_path):
    frames = [3189, 3353, 3550, 3680]
    clip = _clip(
        frames,
        loss_frames=[3550],
        inputs=(
            Edge(ms=3550 * 20 - 400, policy=20, key='q', down=True, dx=0, dy=0),
            Edge(ms=3550 * 20 - 300, policy=20, key='q', down=False, dx=0, dy=0),
        ),
    )
    schema = Assessment.model_json_schema()
    evidence_constraints(set(frames), clip, controls=['w', 'mouse_right', 'q'], move_ids=[1])(schema)
    validator = Draft202012Validator(schema)

    payload = _assessment(
        outcome='defeat',
        evidence_frame=3550,
        terminal_evidence=dict(
            state='visible_defeat',
            source='displayed_frame',
            frame=3680,
            visible_fact='Frame 3680 directly shows the terminal failure overlay and cleared active state.',
        ),
    )
    assert validator.is_valid(payload)
    parsed = Assessment.model_validate(payload)
    parsed.check(set(frames), set(), clip=clip)

    # Full Strategy.learn -> Archive.save -> Archive.restore round-trip.
    strategy = Strategy()
    strategy.entry_examples = [_entry_example('q')]
    called_tools: list[str] = []
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def _reply(*, tool, **_):
        called_tools.append(tool['name'])
        if tool['name'] == 'identify_meter':
            return json.dumps(dict(player_bar=None, evidence='meter not needed in synthetic frames'))
        return json.dumps(payload)

    client._request_function = _reply

    report = strategy.learn(
        episode=_episode_from_clip(clip),
        result=_fake_result(trace=['frame 3295 drive: hold guard', 'frame 3680 debrief: visible defeat']),
        assistance={},
        options=LearningOptions(),
        goal='complete encounter',
        client=client,
        cancel=Event(),
    )
    assert called_tools == ['debrief_episode']
    assert report['status'] == 'reviewed'
    assert report['debrief']['outcome'] == 'defeat'
    assert report['debrief']['terminal_evidence']['state'] == 'visible_defeat'
    assert report['debrief']['terminal_evidence']['frame'] == 3680
    assert report['demoted_opener_controls'] == ['q']
    assert strategy.number == 1 and len(strategy.lessons) == 1
    assert strategy.lessons[-1].reminder()['terminal_evidence']['state'] == 'visible_defeat'

    archive = Archive(tmp_path / 'profile.json', 'a' * 64)
    archive.save(strategy)
    restored = Strategy()
    archive.restore(restored)
    assert restored.number == 1
    assert restored.lessons[-1].debrief.outcome == 'defeat'
    assert restored.lessons[-1].debrief.terminal_evidence == TerminalEvidence(
        state='visible_defeat',
        source='displayed_frame',
        frame=3680,
        visible_fact='Frame 3680 directly shows the terminal failure overlay and cleared active state.',
    )

    compact_latest = summarize_review(report, include_actionable_debrief=True)
    assert compact_latest['debrief']['terminal_evidence']['state'] == 'visible_defeat'
    compact_old = summarize_review(report, include_actionable_debrief=False)
    assert compact_old['debrief'] == {'outcome': 'defeat', 'evidence_frame': 3550}


@pytest.mark.parametrize(
    ('outcome', 'terminal_evidence', 'match'),
    [
        # r164 bug: footage ended mid-combat with no visible death, yet outcome='defeat'.
        (
            'defeat',
            dict(state='ongoing_or_cutoff', source='displayed_frame', frame=3647, visible_fact='Combat still active at 3647.'),
            'outcome="defeat" requires',
        ),
        # Actor claimed defeat without visible confirmation in displayed frames.
        (
            'defeat',
            dict(state='visible_defeat', source='actor_claim_only', frame=None, visible_fact='Actor trace claimed defeat.'),
            'source="displayed_frame"',
        ),
        (
            'defeat',
            dict(state='ongoing_or_cutoff', source='actor_claim_only', frame=None, visible_fact='Only Actor claimed defeat.'),
            'outcome="defeat" requires',
        ),
        # Telemetry-only / no visible confirmation cannot certify defeat.
        (
            'defeat',
            dict(state='visible_defeat', source='telemetry_only', frame=None, visible_fact='Meter dropped to low value.'),
            'source="displayed_frame"',
        ),
        (
            'defeat',
            dict(state='visible_defeat', source='none', frame=None, visible_fact='No terminal screen visible.'),
            'source="displayed_frame"',
        ),
        # Ambiguous / dark-red tinted / occluded frame cannot certify defeat or checkpoint.
        (
            'defeat',
            dict(state='ambiguous', source='displayed_frame', frame=3647, visible_fact='Dark-red overlay obscures frame.'),
            'outcome="defeat" requires',
        ),
        (
            'checkpoint',
            dict(state='ambiguous', source='displayed_frame', frame=3647, visible_fact='Heavy blur obscures screen.'),
            'requires outcome="uncertain"',
        ),
        # Voluntary release cannot be labeled defeat, and actor_claim_only cannot certify voluntary_release or advancing.
        (
            'defeat',
            dict(state='voluntary_release', source='displayed_frame', frame=3647, visible_fact='Stopped to review trial.'),
            'outcome="defeat" requires',
        ),
        (
            'voluntary_release',
            dict(state='voluntary_release', source='actor_claim_only', frame=None, visible_fact='Only actor claim.'),
            'actor_claim_only',
        ),
        (
            'advancing',
            dict(state='ongoing_or_cutoff', source='actor_claim_only', frame=None, visible_fact='Actor claimed progress.'),
            'actor_claim_only',
        ),
        # Contradictory source/frame pairing.
        (
            'defeat',
            dict(state='visible_defeat', source='displayed_frame', frame=None, visible_fact='Missing frame ID.'),
            'frame is required',
        ),
        (
            'uncertain',
            dict(state='ongoing_or_cutoff', source='actor_claim_only', frame=3647, visible_fact='Cannot cite frame.'),
            'frame must be null',
        ),
        # Contradictory visible_defeat with non-defeat outcome.
        (
            'uncertain',
            dict(state='visible_defeat', source='displayed_frame', frame=3647, visible_fact='Visible defeat.'),
            'requires outcome="defeat"',
        ),
    ],
)
def test_ungrounded_defeat_ambiguity_and_actor_claim_substitutions_are_rejected(outcome, terminal_evidence, match):
    with pytest.raises(ValidationError, match=match):
        Assessment.model_validate(_assessment(outcome=outcome, evidence_frame=3647, terminal_evidence=terminal_evidence))


def test_invisible_terminal_state_undisplayed_frame_and_retry_recovery_to_uncertain():
    # Mirrors r164: Actor stopped at frame 3550 claiming defeat; displayed frames end at 3647 with combat ongoing.
    frames = [3189, 3353, 3543, 3647]
    clip = _clip(frames, loss_frames=[3543])

    # Schema forbids citing an undisplayed frame (3550) in terminal_evidence.frame.
    schema = Assessment.model_json_schema()
    evidence_constraints(set(frames), clip, controls=['w', 'mouse_right'], move_ids=[1])(schema)
    validator = Draft202012Validator(schema)
    undisplayed_defeat = _assessment(
        outcome='defeat',
        evidence_frame=3647,
        terminal_evidence=dict(
            state='visible_defeat',
            source='displayed_frame',
            frame=3550,
            visible_fact='Undisplayed decision frame 3550.',
        ),
    )
    assert not validator.is_valid(undisplayed_defeat)
    with pytest.raises(ValueError, match=r'terminal_evidence\.frame=3550'):
        Assessment.model_validate(undisplayed_defeat).check(set(frames), set(), clip=clip)

    # Retry loop rejects ungrounded defeat and recovers cleanly to honest outcome='uncertain'.
    seen_prompts: list[str] = []
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def reply(*, instructions, tool, prompt_text, images, cancel):
        seen_prompts.append(prompt_text)
        if len(seen_prompts) == 1:
            return json.dumps(_assessment(
                outcome='defeat',
                evidence_frame=3647,
                terminal_evidence=dict(
                    state='ongoing_or_cutoff',
                    source='displayed_frame',
                    frame=3647,
                    visible_fact='Frame 3647 still shows active combatants and HUD; footage ended without death.',
                ),
            ))
        return json.dumps(_assessment(
            outcome='uncertain',
            evidence_frame=3647,
            terminal_evidence=dict(
                state='ongoing_or_cutoff',
                source='displayed_frame',
                frame=3647,
                visible_fact='Frame 3647 still shows active combatants and HUD; footage ended without death.',
            ),
            resume=False,
            change='',
            basis='stop',
        ))

    client._request_function = reply
    strategy = Strategy()
    strategy.entry_examples = [_entry_example('q')]
    clip_with_opener = _clip(
        frames,
        loss_frames=[3543],
        inputs=(
            Edge(ms=3543 * 20 - 400, policy=20, key='q', down=True, dx=0, dy=0),
            Edge(ms=3543 * 20 - 300, policy=20, key='q', down=False, dx=0, dy=0),
        ),
    )
    report = strategy.learn(
        episode=_episode_from_clip(clip_with_opener),
        result=_fake_result(trace=[
            'frame 3295 drive: defend close strike',
            'frame 3550 debrief: Actor claimed full defeat screen',
        ]),
        assistance={},
        options=LearningOptions(),
        goal='complete encounter',
        client=client,
        cancel=Event(),
    )

    assert len(seen_prompts) == 2
    first_payload = json.loads(seen_prompts[0])
    assert 'actor_trace' not in first_payload and 'task_state' not in first_payload
    assert first_payload['session_end']['debrief_requested'] is True
    assert first_payload['session_end']['untrusted_actor_stop_note'] == 'frame 3550 debrief: Actor claimed full defeat screen'
    assert first_payload['untrusted_actor_trace'] == ['frame 3295 drive: defend close strike']
    assert 'outcome="defeat" requires' in seen_prompts[1]

    assert report['debrief']['outcome'] == 'uncertain'
    assert report['debrief']['terminal_evidence']['state'] == 'ongoing_or_cutoff'
    assert report['debrief']['resume'] is False
    # Non-defeat uncertain outcome must NOT falsely demote openers under the defeat rule.
    assert report['demoted_opener_controls'] == []
    assert len(strategy.entry_examples) == 1


def test_voluntary_experiment_end_and_ambiguity_are_preserved_and_distinguished():
    frames = [100, 200, 300]
    clip = _clip(frames)
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    # 1) Legitimate voluntary experiment release continues cleanly without being labeled defeat.
    voluntary_payload = _assessment(
        outcome='voluntary_release',
        evidence_frame=200,
        terminal_evidence=dict(
            state='voluntary_release',
            source='displayed_frame',
            frame=300,
            visible_fact='Frame 300 shows active non-defeat scene after isolated timing test release.',
        ),
        resume=True,
        change='shift guard lead earlier by 50ms',
        basis='new_tactic',
    )
    client._request_function = lambda **_: json.dumps(voluntary_payload)
    strategy = Strategy()
    report = strategy.learn(
        episode=_episode_from_clip(clip),
        result=_fake_result(trace=['frame 300 debrief: voluntary release after isolated guard probe']),
        assistance={},
        options=LearningOptions(rounds=3),
        goal='test defense timing',
        client=client,
        cancel=Event(),
    )
    assert report['debrief']['outcome'] == 'voluntary_release'
    assert report['debrief']['terminal_evidence']['state'] == 'voluntary_release'
    assert strategy.lessons[-1].debrief.outcome == 'voluntary_release'

    # Campaign allows continuing after voluntary debrief with a concrete next experiment.
    camp = Campaign.__new__(Campaign)
    camp.config = NS(max_steps=30)
    camp.calls = 5
    camp.options = LearningOptions(rounds=3)
    camp.cancel = NS(is_set=lambda: False)
    camp.run = NS(steering=NS(revision=1), token=NS(reason=None))
    camp.steering = 1
    camp.rounds = [dict(status='blocked', review=report)]
    assert camp._can_continue(_fake_result(debrief_requested=True), report) is None

    # 2) Ambiguous frame with actor_claim_only preserves unknown without forcing continuation.
    ambiguous_payload = _assessment(
        outcome='uncertain',
        evidence_frame=300,
        terminal_evidence=dict(
            state='ambiguous',
            source='actor_claim_only',
            frame=None,
            visible_fact='Screen tint and occlusion prevent confirming end state; only Actor claimed failure.',
        ),
        resume=False,
        change='',
        basis='stop',
    )
    client._request_function = lambda **_: json.dumps(ambiguous_payload)
    report_amb = strategy.learn(
        episode=_episode_from_clip(clip),
        result=_fake_result(trace=['frame 300 debrief: claimed defeat under red tint']),
        assistance={},
        options=LearningOptions(rounds=3),
        goal='test defense timing',
        client=client,
        cancel=Event(),
    )
    assert report_amb['debrief']['outcome'] == 'uncertain'
    assert report_amb['debrief']['terminal_evidence']['state'] == 'ambiguous'
    assert report_amb['debrief']['terminal_evidence']['source'] == 'actor_claim_only'
    assert report_amb['debrief']['terminal_evidence']['frame'] is None
    assert camp._can_continue(_fake_result(debrief_requested=True), report_amb) == 'no_new_experiment'


def test_persistence_and_memory_admission_boundaries_block_ungrounded_defeat_and_preserve_legacy_journals(tmp_path, monkeypatch):
    frames = [100, 200, 300]
    clip = _clip(frames)

    # 1) Exhausting retries on ungrounded defeat leaves Strategy and Archive untouched.
    bad_defeat = _assessment(
        outcome='defeat',
        evidence_frame=300,
        terminal_evidence=dict(
            state='ongoing_or_cutoff',
            source='displayed_frame',
            frame=300,
            visible_fact='Still fighting on frame 300.',
        ),
    )
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)
    client._request_function = lambda **_: json.dumps(bad_defeat)
    strategy = Strategy()
    archive = Archive(tmp_path / 'profile.json', 'b' * 64)
    with pytest.raises(ValidationError, match='outcome="defeat" requires'):
        strategy.learn(
            episode=_episode_from_clip(clip),
            result=_fake_result(),
            assistance={},
            options=LearningOptions(),
            goal='complete encounter',
            client=client,
            cancel=Event(),
        )
    assert strategy.number == 0 and len(strategy.lessons) == 0 and strategy.plan is None
    assert not archive.path.exists()

    # 2) Even if review_episode is bypassed to return a legacy Debrief without terminal_evidence,
    #    Strategy.learn rejects admission before mutating state.
    legacy_defeat = Debrief(
        outcome='defeat',
        evidence_frame=300,
        evidence='ungrounded defeat without terminal_evidence',
        hypothesis='h',
        uncertainty='u',
        encounters=[],
        change='c',
        plan=Stage(**_stage()),
        designs=[],
        public_question=None,
        resume=True,
    )
    stub = NS(
        **legacy_defeat.model_dump(),
        renewal=NS(model_dump=lambda: dict(basis='new_tactic', replaces=None, difference='d')),
        strikes=[],
        false_alarms=[],
        counter_proposals=[],
    )
    monkeypatch.setattr('src.computer_use.fast_actor.learning.strategy.review_episode', lambda *a, **kw: stub)
    with pytest.raises(ValueError, match='structured terminal_evidence'):
        strategy.learn(
            episode=_episode_from_clip(clip),
            result=_fake_result(),
            assistance={},
            options=LearningOptions(),
            goal='complete encounter',
            client=client,
            cancel=Event(),
        )
    assert strategy.number == 0 and len(strategy.lessons) == 0

    # 3) Campaign._publish_review blocks persisting any report whose debrief lacks terminal_evidence.
    camp = Campaign.__new__(Campaign)
    camp.memory = LiveMemory()
    opts = NS(resource=None)
    camp.revision, camp.strategy = camp.memory.acquire_strategy('scene', opts)
    camp.archive = Archive(tmp_path / 'profile2.json', 'c' * 64)
    camp.review_cancel = RunCancellation(Event(), HumanInterruptToken())
    row, state = {}, {}
    bad_report = dict(status='reviewed', id=1, debrief=legacy_defeat.model_dump())
    with pytest.raises(ValueError, match='structured terminal_evidence'):
        camp._publish_review(row, state, bad_report)
    assert state == dict(status='generated')
    assert 'review' not in row and row['uncommitted_review'] == bad_report
    assert not camp.archive.path.exists()

    # 4) Pre-existing persisted Journal JSON without terminal_evidence still loads cleanly via Archive.restore.
    legacy_path = tmp_path / 'learning' / ('d' * 64 + '.json')
    write_record(
        legacy_path,
        Journal(application='d' * 64, latest=1, plan=None, reviews=[legacy_defeat], references=[]),
    )
    legacy_archive = Archive(tmp_path / 'profile_legacy.json', 'd' * 64)
    restored_legacy = Strategy()
    legacy_archive.restore(restored_legacy)
    assert restored_legacy.number == 1
    assert restored_legacy.lessons[0].debrief.outcome == 'defeat'
    assert restored_legacy.lessons[0].debrief.terminal_evidence is None

    # Direct helper check confirms missing terminal_evidence is rejected for new memory admission.
    with pytest.raises(ValueError, match='structured terminal_evidence'):
        verify_debrief_memory_admission(legacy_defeat, frames={100, 200, 300})
