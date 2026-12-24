"""Independent tests for live-learning goal verification (LivePlan -> Loop -> Campaign -> receipt)."""
from __future__ import annotations

import base64
from contextlib import nullcontext
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor import runtime
from src.computer_use.fast_actor.contracts import FastActorConfig, FastActorResult, SteeringQueue
from src.computer_use.fast_actor.gameplay import Gameplay, GameplayView
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.campaign import Campaign
from src.computer_use.fast_actor.learning.contracts import Debrief, LearningOptions, Stage
from src.computer_use.fast_actor.learning.goal_contracts import (
    EvidenceSource,
    GoalAssessment,
    GoalVerificationRecord,
    GoalVerifierSpec,
)
from src.computer_use.fast_actor.learning.goal_evidence import collect_goal_evidence
from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from src.computer_use.fast_actor.learning.strategy import Lesson, Strategy
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_memory import LiveMemory
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.fast_actor.loop import FastDesktopActor
from src.computer_use.fast_actor.model_routing import Endpoint, goal_verifier_role
from src.computer_use.fast_actor.turn_control import RunCancellation
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.observations import Observation
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive
from src.providers.curl_types import CurlTransportError
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_actor_plans import game, select


def _real_jpeg(seed: int, *, width: int = 96, height: int = 64) -> bytes:
    """Encode a real, cv2-decodable JPEG with distinct visual content per seed."""
    rng = np.random.default_rng(seed)
    canvas = rng.integers(20, 235, size=(height, width, 3), dtype=np.uint8)
    cv2.rectangle(canvas, (6, 6), (width - 6, height - 6), ((seed * 53) % 255, (seed * 97) % 255, 180), 2)
    ok, buf = cv2.imencode('.jpg', canvas, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    return buf.tobytes()


_JPEG_PREV = _real_jpeg(11)
_JPEG_EPISODE_47 = _real_jpeg(47)
_JPEG_FINAL_54 = _real_jpeg(54)
_B64_FINAL_54 = base64.b64encode(_JPEG_FINAL_54).decode('ascii')


class _StubVerifierClient:
    """In-memory structured_review verifier stub; records exact prompt/images/constraints."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []
        self.closed = False

    def structured_review(self, name, result_type, instructions, description, *, prompt_text, images, cancel,
                          constrain=None, validate=None):
        schema = result_type.model_json_schema()
        if constrain is not None:
            constrain(schema)
        call = dict(
            name=name,
            result_type=result_type,
            instructions=instructions,
            description=description,
            prompt_text=prompt_text,
            prompt_json=json.loads(prompt_text),
            images=list(images),
            schema=schema,
            cancel=cancel,
        )
        self.calls.append(call)
        outcome = self.handler(call)
        if validate is not None:
            validate(outcome)
        return outcome

    def close(self):
        self.closed = True


def _make_episode(samples=()):
    return NS(frames=list(samples), size=(96, 64), trails=NS(completed=[]))


def _make_sample(frame: int, ms: int, jpeg: bytes):
    return NS(frame=frame, ms=ms, jpeg=jpeg)


def _make_campaign(
    tmp_path: Path,
    *,
    goal: str = 'Reach the designated target milestone and confirm completion screen',
    rounds_budget: int = 3,
    max_steps: int | None = 10,
    review_grace_sec: int = 60,
    prior_round: dict | None = None,
    prior_lesson: Lesson | None = None,
    cancel_event: Event | None = None,
    token: HumanInterruptToken | None = None,
) -> tuple[Campaign, Strategy]:
    mem = LiveMemory()
    scene = NS(controls=frozenset({'w', 'a', 's', 'd', 'move_relative'}))
    options = LearningOptions(rounds=rounds_budget)
    revision, strategy = mem.acquire_strategy(scene, options)
    if prior_lesson is not None:
        strategy.number = prior_lesson.number
        strategy.lessons.append(prior_lesson)
    archive = Archive(tmp_path / 'bindings', 'a' * 64)
    archive.save(strategy)

    tok = token or HumanInterruptToken()
    steering = SteeringQueue()
    camp = Campaign.__new__(Campaign)
    camp.options = options
    camp.config = FastActorConfig(max_steps=max_steps, review_grace_sec=review_grace_sec, enable_hud=False)
    camp.run = NS(goal=goal, token=tok, steering=steering, teaching=NS(since=lambda _: []))
    camp.start = 0.0
    camp.cancel = RunCancellation(cancel_event, tok)
    camp.owner = 'owner'
    camp.service = None
    camp.memory = mem
    camp.guard = NS(session=lambda *a, **kw: nullcontext())
    camp.scene = scene
    camp.bindings = ControlMemory('a' * 64, None)
    camp.revision = revision
    camp.strategy = strategy
    camp.archive = archive
    camp.map_path = None
    camp.loaded = dict(application='a' * 64, prior_reviews=strategy.number)
    camp.guide = None
    camp.teaching_cursor = 0
    camp.rounds = [prior_round] if prior_round is not None else []
    camp.steps = 0
    camp.calls = 0
    camp.stop = None
    camp.steering = steering.revision
    camp.query = None
    camp.lookups = []
    return camp, strategy


def _make_actor(episode):
    attempt = NS(
        navigator=NS(close=lambda: []),
        analyst=NS(close=lambda grace_sec=0.0: [], collect_after_play=lambda ep, st: None),
        binding_start=0,
        episode=episode,
        published_cues={},
        trail_hits=[],
        tutor=None,
        evidence=MissionEvidence(None),
        study=NS(pages={}),
        remember=lambda progress: None,
        report=lambda metadata: [],
    )
    return NS(attempt=attempt, human_guard=NS(session=lambda *a, **kw: nullcontext()))


def _make_done_result(
    *,
    summary: str = 'Actor claims full completion and victory.',
    final_observation: dict | None = None,
    steps: int = 4,
    turns: int = 3,
) -> FastActorResult:
    return FastActorResult(
        status='completed',
        summary=summary,
        steps_executed=steps,
        llm_turns=turns,
        elapsed_ms=2500,
        trace=[f'frame 54 done: {summary}'],
        final_observation=final_observation,
        turn_timings=[],
    )


def _post_release_obs(
    b64: str = _B64_FINAL_54,
    *,
    turn: int = 2,
    run_elapsed_ms: int = 3650,
    timebase: str = 'run_elapsed_ms',
    seq: int | None = None,
    at_ms: int | None = None,
    capture_stage: str | None = 'post_release_refresh',
    shot_id: str | None = None,
) -> dict:
    shot = dict(
        id=shot_id if shot_id is not None else f'gameplay-{turn}',
        image_order=0,
        historical=True,
        window={'id': 1},
        seq=turn if seq is None else seq,
        at_ms=run_elapsed_ms if at_ms is None else at_ms,
        mime_type='image/jpeg',
        base64_image=b64,
    )
    if timebase is not None:
        shot['timebase'] = timebase
    if capture_stage is not None:
        shot['capture_stage'] = capture_stage
    return dict(screenshots=[shot], window={'id': 1}, observation_id=None)


def _session_final_obs(b64: str = _B64_FINAL_54, *, seq: int = 54, session_ms: int = 3400, frame_age_ms: int = 12) -> dict:
    return dict(
        screenshots=[
            dict(
                id=f'gameplay-live-{seq}',
                image_order=0,
                historical=True,
                window={'id': 1},
                seq=seq,
                at_ms=session_ms,
                timebase='session_ms',
                frame_age_ms=frame_age_ms,
                capture_stage='session_final_frame',
                mime_type='image/jpeg',
                base64_image=b64,
            )
        ],
        window={'id': 1},
        observation_id=None,
    )


def _round1_defeat_fixture() -> tuple[dict, Lesson]:
    debrief = Debrief(
        outcome='defeat',
        evidence_frame=2712,
        evidence='Round 1 ended in visible defeat.',
        hypothesis='Late defensive input.',
        uncertainty='Single sample.',
        encounters=[],
        change='Delay offense until safe opening.',
        plan=Stage(objective='Survive opening', tactic='Defend first', verify='No immediate drop', abandon_if='Repeated hit'),
        designs=[],
        public_question=None,
        resume=True,
    )
    lesson = Lesson(number=158, debrief=debrief, changes=())
    row = dict(
        round=1,
        status='blocked',
        actor_status='blocked',
        summary='Round 1 defeat confirmed.',
        transition='continue',
        bindings=dict(updates=[]),
        review=dict(status='reviewed', id=158, debrief=debrief.model_dump()),
        review_state=dict(status='committed', prior_reviews=157, durable=True, latest=158),
    )
    return row, lesson


def test_in_control_session_final_frame_and_untyped_screenshots_are_never_final_post_release(tmp_path, monkeypatch):
    """Third-review counterexamples: session_final_frame, pre/mid-run stages, and untyped screenshots MUST NOT pass."""
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    episode = _make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)])

    cases = [
        ('session_final_frame', _session_final_obs(_B64_FINAL_54, seq=54, session_ms=3400), 'session_final_frame'),
        ('plain_no_stage_no_timebase', dict(screenshots=[dict(id='gameplay-2', mime_type='image/jpeg', base64_image=_B64_FINAL_54)]), 'capture_stage'),
        ('plain_live_id_no_stage', dict(screenshots=[dict(id='gameplay-live-54', seq=54, at_ms=3400, mime_type='image/jpeg', base64_image=_B64_FINAL_54)]), 'capture_stage'),
        ('pre_control_observation', _post_release_obs(capture_stage='pre_control_observation'), 'pre_control_observation'),
        ('mid_run_observation', _post_release_obs(capture_stage='mid_run_observation'), 'mid_run_observation'),
        ('post_action_observation', _post_release_obs(capture_stage='post_action_observation'), 'post_action_observation'),
        ('post_release_missing_timebase', _post_release_obs(timebase=None, capture_stage='post_release_refresh'), 'timebase'),
    ]
    for label, final_obs, expected_substr in cases:
        result = _make_done_result(final_observation=final_obs)
        bundle = collect_goal_evidence(result, episode)
        assert not bundle.has_final_image, f'{label} must not have has_final_image=True'
        assert bundle.final_source_id is None, f'{label} must not expose final_source_id'
        assert all(not s.is_final and s.role == 'historical_context' for s in bundle.sources), label
        assert bundle.missing_reason and expected_substr in bundle.missing_reason, (label, bundle.missing_reason)

        camp, _ = _make_campaign(tmp_path, rounds_budget=3)
        called = []
        camp.complete(_make_actor(episode), result, {}, lambda: called.append(True))
        assert not called, f'{label} must not invoke verifier model'
        assert camp.stop == 'goal_missing_evidence', label
        receipt = apply_learning_outcome(dict(result.to_tool_payload(), learning=camp.payload()))
        assert receipt['status'] == 'unverified' and receipt['goal_verification']['verified'] is False, label


def test_unique_final_source_prevents_stale_episode_frame_47_from_passing_over_final_54(tmp_path, monkeypatch):
    """Post-release final_observation is the unique FINAL; citing only episode_frame:47 is rejected."""
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    episode = _make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)])
    final_obs = _post_release_obs(
        _B64_FINAL_54, timebase='session_ms', seq=54, at_ms=3400, capture_stage='post_release_refresh', shot_id='refresh-54',
    )
    result = _make_done_result(final_observation=final_obs)

    bundle = collect_goal_evidence(result, episode)
    assert bundle.evidence_error is None
    assert bundle.has_final_image and bundle.final_source_id == 'final_observation'
    assert [s.source_id for s in bundle.sources] == ['episode_frame:47', 'final_observation']
    assert [s.is_final for s in bundle.sources] == [False, True]
    assert [s.role for s in bundle.sources] == ['historical_context', 'final_post_release']
    assert bundle.sources[0].capture_stage == 'episode_sample' and bundle.sources[1].capture_stage == 'post_release_refresh'

    camp, _ = _make_campaign(tmp_path, rounds_budget=3)
    stale_citing_client = _StubVerifierClient(
        lambda call: GoalAssessment(
            verdict='satisfied',
            visible_facts=['Saw milestone in earlier frame 47.'],
            goal_alignment='Matched frame 47 only.',
            missing_or_contradicting='',
            cited_sources=['episode_frame:47'],
        )
    )
    camp.complete(_make_actor(episode), result, {}, lambda: stale_citing_client)
    assert stale_citing_client.closed
    assert camp.stop == 'goal_verification_failed'
    assert 'final_observation' in camp.rounds[-1]['error']
    receipt = apply_learning_outcome(dict(result.to_tool_payload(), learning=camp.payload()))
    assert receipt['status'] == 'unverified' and receipt['goal_verification']['verified'] is False


def test_467_episode_frames_only_decode_selected_context_and_validate_latest_by_metadata(monkeypatch):
    """467 episode frames must NOT decode all 467 JPEGs; at most 2 context frames + 1 final decoded."""
    base_jpeg = _real_jpeg(100)
    frames = [_make_sample(i, i * 33, base_jpeg if i < 465 else _real_jpeg(200 + i)) for i in range(1, 468)]
    episode = _make_episode(frames)
    final_obs = _post_release_obs(_B64_FINAL_54, turn=4, run_elapsed_ms=16000)

    decode_calls = 0
    real_imdecode = cv2.imdecode

    def spy_imdecode(*args, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        return real_imdecode(*args, **kwargs)

    monkeypatch.setattr(cv2, 'imdecode', spy_imdecode)
    bundle = collect_goal_evidence(_make_done_result(final_observation=final_obs), episode)
    assert bundle.has_final_image and bundle.evidence_error is None
    assert len(bundle.sources) == 3  # 1 earlier (~1500ms prior) + 1 last (467) + 1 post_release_refresh
    assert bundle.sources[-2].source_id == 'episode_frame:467' and bundle.sources[-2].is_final is False
    assert bundle.sources[-1].source_id == 'final_observation' and bundle.sources[-1].is_final is True
    assert decode_calls == 3  # 1 final_observation + 2 selected episode context frames (NOT 467!)

    # Metadata-based staleness detection works without decoding all 467 frames.
    decode_calls = 0
    stale_obs = _post_release_obs(_B64_FINAL_54, timebase='session_ms', seq=460, at_ms=15000, capture_stage='post_release_refresh')
    stale_bundle = collect_goal_evidence(_make_done_result(final_observation=stale_obs), episode)
    assert not stale_bundle.has_final_image and stale_bundle.evidence_error is not None
    assert 'Stale final_observation' in stale_bundle.evidence_error and '467' in stale_bundle.evidence_error
    assert decode_calls <= 3


def test_real_loop_call_order_stages_and_legitimate_completion_and_publish_failure(game, tmp_path, monkeypatch):
    """Exercise real FastDesktopActor.run loop order: pre_control_observation -> post_release_refresh, plus publish failure."""
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    service, device = game
    device.relative = lambda dx, dy: None
    scope = select(service, 'owner', continuous=None, controls=['move_relative', 'w', 'a'])

    # 1) Legitimate live completion path: observe opening stage then post_release_refresh stage in order.
    observed_stages: list[str] = []
    actor_calls = []

    def decide_live(**kw):
        actor_calls.append(1)
        if len(actor_calls) == 1:
            return Decision(kind='drive', summary='move once', drive=Drive(view='pan', keys=['w'], keys_ms=50))
        return Decision(kind='done', summary='reached target')

    actor_obj = FastDesktopActor(
        service,
        NS(decide_live=decide_live, close=lambda: None),
        config=FastActorConfig(max_steps=4, enable_hud=False, enable_human_guard=True),
    )
    res = actor_obj.run(
        owner='owner',
        goal='Verify post-release completion',
        gameplay=scope,
        on_frame_event=lambda ev: observed_stages.append(ev['screenshots'][0]['capture_stage']),
    )
    assert res.status == 'completed'
    assert observed_stages == ['pre_control_observation', 'post_release_refresh']
    assert res.final_observation['screenshots'][0]['capture_stage'] == 'post_release_refresh'
    assert res.final_observation['screenshots'][0]['timebase'] == 'run_elapsed_ms'

    camp, _ = _make_campaign(tmp_path, goal='Verify post-release completion', rounds_budget=2)
    camp.complete(
        _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)])),
        res,
        {},
        lambda: _StubVerifierClient(lambda _: GoalAssessment(
            verdict='satisfied',
            visible_facts=['Post-release refresh shows target state.'],
            goal_alignment='Original goal is visibly confirmed.',
            missing_or_contradicting='',
            cited_sources=['final_observation'],
        )),
    )
    assert camp.stop == 'goal_verified'
    brief = handoff(dict(res.to_tool_payload(), assistance={}, learning=camp.payload()), tmp_path)
    assert brief['status'] == 'success' and brief['goal_verification']['verified'] is True

    # 2) Field incident 199a66dada1644d3aa7888e2278d8687: publish(result) raises Observation is missing, expired, or already consumed.
    scope2 = select(service, 'owner', continuous=None, controls=['move_relative', 'w', 'a'])
    actor_calls2 = []

    def decide_live2(**kw):
        actor_calls2.append(1)
        if len(actor_calls2) == 1:
            return Decision(kind='drive', summary='move once', drive=Drive(view='pan', keys=['w'], keys_ms=50))
        return Decision(kind='done', summary='claims done before publish fails')

    orig_actor_ref = service.actor_reference
    ref_calls = []

    def fail_on_post_release_publish(owner, args, cancel):
        ref_calls.append(args)
        # Call 1: initial gameplay scope check; Call 2: opening publish; Call 3: post-release publish(result).
        if len(ref_calls) == 3:
            raise ComputerUseError('Observation is missing, expired, or already consumed.')
        return orig_actor_ref(owner, args, cancel)

    monkeypatch.setattr(service, 'actor_reference', fail_on_post_release_publish)
    actor_obj2 = FastDesktopActor(
        service,
        NS(decide_live=decide_live2, close=lambda: None),
        config=FastActorConfig(max_steps=4, enable_hud=False, enable_human_guard=True),
    )
    res_failed = actor_obj2.run(owner='owner', goal='Verify post-release completion', gameplay=scope2)
    assert res_failed.status == 'blocked'
    assert 'Observation is missing, expired, or already consumed' in res_failed.summary
    # Even if fallback last_evidence (session_final_frame) is attached, it MUST NEVER certify completion.
    assert res_failed.final_observation is not None
    assert res_failed.final_observation['screenshots'][0]['capture_stage'] == 'session_final_frame'
    fallback_bundle = collect_goal_evidence(res_failed, _make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    assert not fallback_bundle.has_final_image and fallback_bundle.final_source_id is None


@pytest.mark.parametrize('label,bad_b64,expected_fragment', [
    ('corrupted_base64', '!!!not-valid-base64!!!', 'invalid base64'),
    ('plain_text_base64', base64.b64encode(b'plain text is not a jpeg image').decode('ascii'), 'JPEG header'),
    ('truncated_jpeg', base64.b64encode(b'\xff\xd8\xff\xe0truncated_not_a_real_jpeg').decode('ascii'), 'raster image decode'),
    ('empty_string', '   ', 'empty'),
])
def test_corrupted_or_non_image_base64_surfaces_verification_failed_with_reason(
    tmp_path, monkeypatch, label, bad_b64, expected_fragment,
):
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    episode = _make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)])
    result = _make_done_result(final_observation=_post_release_obs(bad_b64))

    bundle = collect_goal_evidence(result, episode)
    assert not bundle.has_final_image
    assert bundle.evidence_error is not None and expected_fragment in bundle.evidence_error

    camp, _ = _make_campaign(tmp_path)
    called = []
    camp.complete(_make_actor(episode), result, {}, lambda: called.append(True))
    assert not called and camp.stop == 'goal_verification_failed'
    assert expected_fragment in camp.rounds[-1]['error']
    receipt = apply_learning_outcome(dict(result.to_tool_payload(), learning=camp.payload()))
    assert receipt['status'] == 'unverified' and expected_fragment in receipt['goal_verification']['error']


def test_real_capture_chain_timebase_and_seq_regression():
    """Verify retain_evidence uses session_ms (engine.origin) and GameplayView requires explicit capture_stage."""
    win = dict(id=77, app='demo.exe', pid=99, process_started='t0', title='demo')
    raw_frame = np.full((120, 160, 3), 90, dtype=np.uint8)
    ok, png = cv2.imencode('.png', raw_frame)
    assert ok
    obs = Observation(
        owner='owner', window=win, rect=(0, 0, 160, 120), elements=[], focus=None,
        created=0.0, generation=1, has_image=True, native_focus=None, refresh_window=win,
        options={'image_profile': 'fast', 'capture_mode': 'window'},
        image_width=160, image_height=120, reference_image=png.tobytes(),
    )
    gp = Gameplay(
        window=win, observation_id='obs-1',
        area={'x': 10, 'y': 10, 'width': 100, 'height': 80},
        controls=['w', 'move_relative'], continuous=True,
    )
    view = GameplayView(gp, obs)
    frame = Frame(seq=54, captured=103.4, arrived=103.41, pixels=np.full((120, 160, 4), 120, dtype=np.uint8))

    live_ev = view.live_evidence(frame, 3400)
    assert live_ev is not None
    live_shot = live_ev['screenshots'][0]
    assert live_shot['seq'] == 54 and live_shot['at_ms'] == 3400
    assert live_shot['timebase'] == 'session_ms' and live_shot['capture_stage'] == 'session_final_frame'
    assert isinstance(live_shot['frame_age_ms'], int)

    _, opening_ev = view.evidence(obs, {}, seq=1, elapsed=120, capture_stage='pre_control_observation')
    assert opening_ev['screenshots'][0]['capture_stage'] == 'pre_control_observation'
    _, refresh_ev = view.evidence(obs, {}, seq=2, elapsed=3650, capture_stage='post_release_refresh')
    assert refresh_ev['screenshots'][0]['capture_stage'] == 'post_release_refresh'
    assert refresh_ev['screenshots'][0]['timebase'] == 'run_elapsed_ms'

    captured_args = []
    stub_view = NS(scope=gp, live_evidence=lambda fr, ms: captured_args.append((fr.seq, ms)) or None)
    plan = LivePlan(stub_view, None, 'goal', [], 1, [], None)

    class _ClockEngine:
        def __init__(self, *a, **kw):
            self.origin = 100.0
            self.token = NS(reason='review_complete', trigger=lambda r: None)
            self.errors, self.remaining_workers = [], []
            self.expired_evaluations = self.probe_skips = 0
            self.feedback = NS(stats=lambda: {'evaluated': 1, 'evaluated_fps': 60.0})
            self.scheduler = NS(held=False, stats=lambda: {'policies': 0})

        def diagnostics(self):
            return {}

        def execute(self, window, monitor, device, stream, detector, tracker, make_scheduler, *,
                    workers=(), finish_on_cap=False, on_final_frame=None):
            on_final_frame(Frame(seq=54, captured=103.4, arrived=103.41, pixels=np.zeros((10, 10, 4), dtype=np.uint8)))
            return {'input_events': []}

    from src.computer_use.fast_actor import live_session
    from src.computer_use.realtime import drive_vision
    orig_engine, orig_det, orig_wgc = live_session.ReflexEngine, drive_vision.DriveDetector, live_session.reflex.WgcStream
    try:
        live_session.ReflexEngine = _ClockEngine
        drive_vision.DriveDetector = lambda *a, **kw: NS(panorama=NS(estimate=None))
        live_session.reflex.WgcStream = lambda *a, **kw: NS(max_frame_age=0.2, stats=lambda: {})
        plan.execute(NS(reflex_device=lambda *a: NS(limit_pointer=lambda _: None)), win, obs, object(), NS(is_set=lambda: False))
    finally:
        live_session.ReflexEngine, drive_vision.DriveDetector, live_session.reflex.WgcStream = orig_engine, orig_det, orig_wgc

    assert captured_args == [(54, 3400)]


def test_strict_contracts_forbid_non_post_release_final_or_inconsistent_records():
    with pytest.raises(ValidationError):
        EvidenceSource(
            source_id='final_observation', kind='final_observation', role='final_post_release',
            is_final=True, capture_stage='session_final_frame', frame_seq=54, session_ms=3400,
            timebase='session_ms', image_size=(96, 64),
        )

    with pytest.raises(ValidationError):
        EvidenceSource(
            source_id='final_observation', kind='final_observation', role='final_post_release',
            is_final=True, capture_stage='post_release_refresh', timebase='unknown', image_size=(96, 64),
        )

    final_src = EvidenceSource(
        source_id='final_observation', kind='final_observation', role='final_post_release',
        is_final=True, capture_stage='post_release_refresh', turn_seq=2, run_elapsed_ms=3650,
        timebase='run_elapsed_ms', image_size=(96, 64),
    )
    ep_src = EvidenceSource(
        source_id='episode_frame:47', kind='episode_frame', role='historical_context',
        is_final=False, capture_stage='episode_sample', frame_seq=47, session_ms=2900,
        timebase='session_ms', image_size=(96, 64),
    )
    with pytest.raises(ValidationError):
        GoalVerificationRecord(
            status='verified', verified=True, verdict='satisfied', actor_reported_done=True,
            visible_facts=['Old frame.'], goal_alignment='Done.',
            cited_sources=['episode_frame:47'], available_sources=[ep_src, final_src],
        )

    # Rejected record citing an unreferenced source or contradictory verdict must fail contract validation.
    with pytest.raises(ValidationError):
        GoalVerificationRecord(
            status='rejected', verified=False, verdict='not_met', actor_reported_done=True,
            visible_facts=['Scene incomplete.'], goal_alignment='Unmet.',
            missing_or_contradicting='Still in corridor.', cited_sources=['unknown_source'],
            available_sources=[final_src],
        )
    with pytest.raises(ValidationError):
        GoalVerificationRecord(
            status='rejected', verified=False, verdict='satisfied', actor_reported_done=True,
            visible_facts=['Scene incomplete.'], goal_alignment='Unmet.',
            missing_or_contradicting='Still in corridor.', cited_sources=['final_observation'],
            available_sources=[final_src],
        )

    # Contradictory top-level vs last-round goal_verification fails closed on BOTH top-level and last round.
    valid_verified = GoalVerificationRecord(
        status='verified', verified=True, verdict='satisfied', actor_reported_done=True,
        visible_facts=['Completion banner visible.'], goal_alignment='Matches goal.',
        missing_or_contradicting='', cited_sources=['final_observation'], available_sources=[final_src],
    ).model_dump()
    valid_rejected = GoalVerificationRecord(
        status='rejected', verified=False, verdict='not_met', actor_reported_done=True,
        visible_facts=['Still in corridor.'], goal_alignment='Unmet.',
        missing_or_contradicting='Banner absent.', cited_sources=['final_observation'], available_sources=[final_src],
    ).model_dump()
    contradictory = apply_learning_outcome({
        'status': 'success',
        'actor_status': 'completed',
        'summary': 'Claimed done.',
        'goal_verification': valid_verified,
        'learning': {
            'stop': 'goal_verified',
            'rounds': [{'round': 1, 'status': 'unverified', 'goal_verification': valid_rejected}],
        },
    })
    assert contradictory['status'] == 'unverified'
    assert contradictory['goal_verification']['status'] == 'verification_failed'
    assert contradictory['goal_verification']['verified'] is False
    assert contradictory['learning']['rounds'][0]['goal_verification'] == contradictory['goal_verification']
    assert contradictory['learning']['rounds'][0]['status'] == 'unverified'


def test_false_completion_still_in_scene_rejected_preserves_round1_and_blind_to_actor_claim(tmp_path, monkeypatch):
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    prior_row, prior_lesson = _round1_defeat_fixture()
    camp, strategy = _make_campaign(tmp_path, rounds_budget=4, prior_round=prior_row, prior_lesson=prior_lesson)
    actor_claim = 'FAKE_VICTORY_CLAIM_999: already reached ending screen and stopped input.'
    episode = _make_episode([_make_sample(24, 1400, _JPEG_PREV), _make_sample(47, 2900, _JPEG_EPISODE_47)])
    result = _make_done_result(summary=actor_claim, final_observation=_post_release_obs())

    created_clients: list[_StubVerifierClient] = []
    verifier_spec = GoalVerifierSpec(
        factory=lambda: created_clients.append(_StubVerifierClient(lambda call: GoalAssessment(
            verdict='not_met',
            visible_facts=['Character is still on stone steps in normal traversal.'],
            goal_alignment='Target milestone not visible.',
            missing_or_contradicting='Still in intermediate traversal scene.',
            cited_sources=['final_observation', 'episode_frame:47'],
        ))) or created_clients[-1],
        descriptor=dict(role='verifier', provider_id='deepseek', model='deepseek-flash', reasoning_effort='low'),
    )
    camp.complete(_make_actor(episode), result, dict(requests=2, completed=2, delivered=1), lambda: (_ for _ in ()).throw(AssertionError('unused')), verifier_spec)

    assert len(created_clients) == 1 and created_clients[0].closed
    prompt_text = created_clients[0].calls[0]['prompt_text']
    assert actor_claim not in prompt_text and 'FAKE_VICTORY_CLAIM_999' not in prompt_text
    assert 'actor_status' not in prompt_text and 'actor_trace' not in prompt_text
    assert len(camp.rounds) == 2 and camp.rounds[0]['status'] == 'blocked' and strategy.number == 158
    assert camp.stop == 'goal_not_met'

    brief = handoff(dict(result.to_tool_payload(), assistance=dict(requests=2, completed=2, delivered=1), learning=camp.payload()), tmp_path)
    assert brief['status'] == 'unverified' and brief['actor_status'] == 'completed'
    assert brief['actor_summary'] == actor_claim and actor_claim not in brief['summary']
    assert brief['goal_verification']['verified'] is False
    assert json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))['status'] == 'unverified'


def test_unknown_missing_timeout_exception_review_failed_and_cancel_never_succeed(tmp_path, monkeypatch):
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)

    # Unknown
    camp_u, _ = _make_campaign(tmp_path)
    res_u = _make_done_result(final_observation=_post_release_obs())
    camp_u.complete(_make_actor(_make_episode()), res_u, {}, lambda: _StubVerifierClient(lambda _: GoalAssessment(
        verdict='unknown', visible_facts=['Fade screen.'], goal_alignment='Unclear.',
        missing_or_contradicting='Ambiguous transition.', cited_sources=['final_observation'],
    )))
    assert camp_u.stop == 'goal_unknown'
    assert apply_learning_outcome(dict(res_u.to_tool_payload(), learning=camp_u.payload()))['status'] == 'unverified'

    # Truly missing (None / empty screenshots) and historical-only
    for final_obs, ep in [(None, []), ({'screenshots': []}, []), (None, [_make_sample(47, 2900, _JPEG_EPISODE_47)])]:
        camp_m, _ = _make_campaign(tmp_path)
        res_m = _make_done_result(final_observation=final_obs)
        camp_m.complete(_make_actor(_make_episode(ep)), res_m, {}, lambda: (_ for _ in ()).throw(AssertionError('no call')))
        assert camp_m.stop == 'goal_missing_evidence'
        assert apply_learning_outcome(dict(res_m.to_tool_payload(), learning=camp_m.payload()))['status'] == 'unverified'

    # Timeout
    camp_t, _ = _make_campaign(tmp_path, review_grace_sec=0)
    res_t = _make_done_result(final_observation=_post_release_obs())
    camp_t.complete(_make_actor(_make_episode()), res_t, {}, lambda: _StubVerifierClient(lambda _: (_ for _ in ()).throw(AssertionError('expired'))))
    assert camp_t.stop == 'goal_verification_expired'
    assert apply_learning_outcome(dict(res_t.to_tool_payload(), learning=camp_t.payload()))['status'] == 'unverified'

    # Transport exception
    camp_e, _ = _make_campaign(tmp_path)
    res_e = _make_done_result(final_observation=_post_release_obs())
    err_client = _StubVerifierClient(lambda _: (_ for _ in ()).throw(CurlTransportError('secret-url', curl_exit_code=28)))
    camp_e.complete(_make_actor(_make_episode()), res_e, {}, lambda: err_client)
    assert err_client.closed and camp_e.stop == 'goal_verification_failed' and 'secret-url' not in str(camp_e.rounds[-1])
    assert apply_learning_outcome(dict(res_e.to_tool_payload(), learning=camp_e.payload()))['status'] == 'unverified'

    # review_failed receipt shape
    prior_row, _ = _round1_defeat_fixture()
    reproduced = {
        'status': 'success', 'actor_status': 'completed', 'summary': '已亲眼确认通关',
        'steps_executed': 19, 'llm_turns': 22, 'elapsed_ms': 46826, 'trace': ['frame 2519 done'],
        'assistance': {},
        'learning': {
            'loaded': {'application': 'b' * 64}, 'stop': 'review_failed',
            'rounds': [prior_row, {'round': 2, 'status': 'completed', 'transition': 'review_failed', 'error': 'change: Field required', 'bindings': {'updates': []}}],
        },
    }
    fixed = handoff(reproduced, tmp_path)
    assert fixed['status'] == 'unverified' and fixed['goal_verification']['verified'] is False


@pytest.mark.parametrize('mode,expected_stop,expected_top_status', [
    ('double_escape', 'double_escape', 'interrupted_by_user'),
    ('external_cancel', 'cancelled', 'stopped'),
    ('steered', 'steered', 'stopped'),
])
def test_cancellation_and_steering_during_verification_fail_closed(tmp_path, monkeypatch, mode, expected_stop, expected_top_status):
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    cancel_ev, tok = Event(), HumanInterruptToken()
    camp, _ = _make_campaign(tmp_path, cancel_event=cancel_ev, token=tok)
    res = _make_done_result(final_observation=_post_release_obs())

    def handler(call):
        if mode == 'double_escape':
            tok.trigger('double_escape', 'User pressed double Esc')
            raise CancellationRequested('double_escape')
        if mode == 'external_cancel':
            cancel_ev.set()
            raise CancellationRequested('cancelled')
        camp.run.steering.push('Change target instead')
        return GoalAssessment(
            verdict='satisfied', visible_facts=['Old goal.'], goal_alignment='Matched.',
            missing_or_contradicting='', cited_sources=['final_observation'],
        )

    client = _StubVerifierClient(handler)
    camp.complete(_make_actor(_make_episode()), res, {}, lambda: client)
    assert client.closed and camp.stop == expected_stop
    receipt = apply_learning_outcome(dict(res.to_tool_payload(), learning=camp.payload()))
    assert receipt['status'] == expected_top_status and receipt['goal_verification']['verified'] is False


def test_dispatch_fast_task_respects_configured_verifier_role_and_emits_no_subsequent_input(game, tmp_path, monkeypatch):
    """End-to-end dispatch_fast_task respects configured verifier role, uses post_release_refresh, stops cleanly."""
    from src.computer_use_settings import ComputerUseSettings
    from src.config_loader import ConfigLoader

    service, device = game
    device.relative = lambda dx, dy: None
    scope = select(service, 'owner', continuous=None, controls=['move_relative', 'w', 'a'])

    settings = ComputerUseSettings(
        complex_mission=True, director=dict(source='actor'),
        auto_learn=True, rounds=3, game_steps=5, enable_hud=False, use_websocket=False, assistance='parallel',
        actor=dict(source='custom', provider_id='p_actor', model='actor-fast', reasoning_effort='low'),
        verifier=dict(source='custom', provider_id='p_verifier', model='verifier-dedicated', reasoning_effort='medium'),
        review=dict(source='custom', provider_id='p_review', model='review-model', reasoning_effort='high'),
        planner=dict(source='custom', provider_id='p_planner', model='planner-strong', reasoning_effort='high'),
    )
    monkeypatch.setattr(runtime, 'load_computer_use_settings', lambda: settings)
    monkeypatch.setattr(ConfigLoader, 'get_provider_config', lambda _, pid: dict(provider='openai', apiKey='test', pid=pid))
    monkeypatch.setattr(runtime, 'current_tool_task', lambda: NS(task_id='task-e2e'))
    monkeypatch.setattr(runtime, 'get_service', lambda: service)
    monkeypatch.setattr(runtime, 'owner_for_agent', lambda _: 'owner')
    monkeypatch.setattr(runtime, 'profile_folder', lambda _: tmp_path / 'bindings')
    monkeypatch.setattr('src.computer_use.fast_actor.learning.library.project_root', lambda: tmp_path)
    monkeypatch.setattr(runtime, 'report_tool_progress', lambda *a, **kw: None)
    monkeypatch.setattr('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress', lambda *a, **kw: None)
    monkeypatch.setattr('src.computer_use.fast_actor.learning.campaign.report_tool_progress', lambda *a, **kw: None)
    monkeypatch.setattr(runtime, 'suspend_direct_session', lambda owner, keep_hud=True: (None, '', lambda: None))

    actor_turns, verifier_models, refresh_called, allocations = [], [], [], []

    class FakeVisionClient:
        def __init__(self, cfg, *, provider_config=None):
            self.config = cfg

        def decide_live(self, **kw):
            assert allocations and allocations[0] == 'p_actor'
            actor_turns.append(self.config.model)
            if len(actor_turns) == 1:
                return Decision(kind='drive', summary='move forward', drive=Drive(view='pan', keys=['w'], keys_ms=50))
            return Decision(kind='done', summary='Actor falsely asserts stage cleared')

        def structured_review(self, name, result_type, instructions, description, *, prompt_text, images, cancel,
                              constrain=None, validate=None):
            if name == 'coordinate_mission':
                allocations.append(self.config.provider)
                return result_type(action='revise', evidence='unconfirmed', actor='check', planner='test',
                                   verifier='measure', review='compare', hypothesis='progress',
                                   counterexample='same room', frames=json.loads(prompt_text)['available_frames'])
            if name == 'verify_goal_completion':
                verifier_models.append((self.config.provider_id, self.config.model, self.config.reasoning_effort))
                assert 'Actor falsely asserts stage cleared' not in prompt_text
                payload = json.loads(prompt_text)
                finals = [s for s in payload['evidence_sources'] if s['is_final']]
                assert len(finals) == 1 and finals[0]['capture_stage'] == 'post_release_refresh'
                ans = GoalAssessment(
                    verdict='not_met', visible_facts=['Initial corridor still visible.'],
                    goal_alignment='Goal condition absent.', missing_or_contradicting='Target state absent.',
                    cited_sources=['final_observation'],
                )
                if validate is not None:
                    validate(ans)
                return ans
            if name == 'verify_effect':
                return result_type(
                    place='corridor', revisit=None, effect='view_only',
                    goal_progress='neutral', affected_subject='unrelated_or_view',
                    limitation='', evidence='corridor',
                    milestone='', note='', bindings=[], tracked_objective=None, current_landmark=None,
                    availability=None, waypoint=None,
                )
            if name == 'plan_course':
                return result_type(status='on_course', evidence='corridor', objective='advance', verify='new room')
            raise AssertionError(f'Unexpected structured_review call: {name}')

        def close(self):
            pass

    class TestDirector:
        def __init__(self, profile, endpoint, *args):
            self.endpoint = endpoint

        def __call__(self):
            return FakeVisionClient(self.endpoint)

        def finish(self):
            pass

        def summary(self):
            return dict(turns=len(allocations))

    monkeypatch.setattr('src.computer_use.fast_actor.mission_agent.AgentParkDirector', TestDirector)
    monkeypatch.setattr(runtime, 'OpenAIResponsesFastVisionClient', FakeVisionClient)
    orig_refresh = Campaign.refresh
    monkeypatch.setattr(Campaign, 'refresh', lambda self, gp: refresh_called.append(True) or orig_refresh(self, gp))

    raw = runtime.dispatch_fast_task(
        goal='Reach the final destination banner',
        gameplay=scope.model_dump(exclude_none=True),
        learning=dict(rounds=3),
        max_steps=5,
        agent=NS(provider_name='outer', config={'model': 'outer-model'}),
    )
    out = json.loads(raw)
    assert out['status'] == 'unverified' and out['actor_status'] == 'completed', out
    assert out['computer_use']['director']['replays'] == 1
    assert out['goal_verification']['status'] == 'rejected' and out['goal_verification']['verified'] is False
    assert verifier_models == [('p_verifier', 'verifier-dedicated', 'medium')]
    assert out['learning']['stop'] == 'goal_not_met' and out['learning']['round_count'] == 1
    assert not refresh_called and len(actor_turns) == 2 and device.events == [('w', True), ('w', False)]


def test_goal_verifier_role_respects_configured_verifier_and_non_learning_isolation():
    actor_ep = Endpoint('deepseek', 'deepseek-flash', 'low')
    verifier_same = Endpoint('deepseek', 'deepseek-flash', 'low')
    planner_diff = Endpoint('openai', 'gpt-5', 'high')
    review_diff = Endpoint('anthropic', 'claude', 'high')

    assert goal_verifier_role({'actor': actor_ep, 'verifier': verifier_same, 'review': review_diff, 'planner': planner_diff}) == ('verifier', verifier_same)
    assert goal_verifier_role({'actor': actor_ep, 'review': review_diff, 'planner': planner_diff}) == ('review', review_diff)
    desktop_payload = {'status': 'success', 'actor_status': 'completed', 'summary': 'Clicked OK.'}
    assert apply_learning_outcome(desktop_payload) == desktop_payload
