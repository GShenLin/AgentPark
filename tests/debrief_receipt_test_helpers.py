"""Shared offline fixtures for whole-round debrief receipt diagnostic regression tests.

Uses real LiveMemory, Campaign, Strategy, review_episode, OpenAIResponsesFastVisionClient,
and receipt.handoff with synthetic CurlHttpTransport responses and in-memory state only.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import json
from pathlib import Path
from threading import Event
from time import perf_counter
from types import SimpleNamespace as NS
from unittest.mock import patch

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.campaign import Campaign
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence
from src.computer_use.fast_actor.learning.receipt import handoff
from src.computer_use.fast_actor.learning.recording import Clip, Sample
from src.computer_use.fast_actor.learning.study import PageStudy
from src.computer_use.fast_actor.live_memory import LiveMemory
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from src.runtime_cancellation import CancellationRequested

CANARY = 'SYNTHETIC_RECEIPT_CANARY_77'
SECRET_KEY = f'Bearer {CANARY}_sk-secret-0123456789abcdef'
TOOL = 'debrief_episode'
PRIOR_PROGRESS_PLACE = 'verified-courtyard-progress'


def make_clip(frame_ids: list[int] | None = None, *, with_loss: bool = False) -> Clip:
    ids = frame_ids or [100, 200, 300, 400]
    samples = []
    for idx, fid in enumerate(ids):
        loss = Loss(frame=fid, at_ms=fid * 10, confirmed_ms=fid * 10 + 100, before=1.0, after=0.8) if (with_loss and idx == 1) else None
        samples.append(Sample(
            frame=fid,
            ms=fid * 10,
            segment=1,
            jpeg=b'\xff\xd8\xff\xd9',
            level=0.8 if loss else 1.0,
            loss=loss,
            motion=Motion((0.0, 0.0, 1.0), ()),
            policy=1,
        ))
    return Clip(tuple(samples), (), (), ())


def make_debrief(
    *,
    evidence_frame: int = 300,
    terminal_frame: int = 300,
    evidence: str = 'boss stepped forward and swung',
    tactic: str = 'delay guard by 80ms after startup',
    outcome: str = 'defeat',
    encounters=None,
    designs=None,
    strikes=None,
    false_alarms=None,
    public_question=None,
    resume: bool = True,
    change: str = 'delay guard timing by 80ms',
) -> dict:
    return dict(
        outcome=outcome,
        evidence_frame=evidence_frame,
        terminal_evidence=dict(
            state='visible_defeat' if outcome == 'defeat' else 'ongoing_or_cutoff',
            source='displayed_frame',
            frame=terminal_frame,
            visible_fact='visible state shown on final frame',
        ),
        evidence=evidence,
        hypothesis='guard pressed too early',
        uncertainty='camera turned on recovery',
        encounters=(
            [dict(actor='boss', first=100, last=200, sequence='startup to impact', result='contact', confidence='clear')]
            if encounters is None else list(encounters)
        ),
        change=change,
        plan=dict(objective='survive combo', tactic=tactic, verify='no HP drop', abandon_if='two hits'),
        designs=[] if designs is None else list(designs),
        public_question=public_question,
        resume=resume,
        renewal=dict(basis='new_tactic', replaces=None, difference='tighter guard timing'),
        false_alarms=[] if false_alarms is None else list(false_alarms),
        strikes=[] if strikes is None else list(strikes),
        counter_proposals=[],
    )


def chat_tool_response(tool_name: str, arguments: dict | str) -> CurlResponse:
    raw_args = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=True)
    body = {
        'choices': [{'message': {'tool_calls': [{'type': 'function', 'function': {'name': tool_name, 'arguments': raw_args}}]}}]
    }
    return CurlResponse(body=json.dumps(body), status_code=200)


def sse_tool_response(tool_name: str, arguments: dict | str) -> CurlResponse:
    raw_args = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    event = {
        'type': 'response.completed',
        'response': {
            'status': 'completed',
            'output': [{'type': 'function_call', 'name': tool_name, 'arguments': raw_args, 'status': 'completed'}],
        },
    }
    return CurlResponse(body=f"event: response.completed\r\ndata: {json.dumps(event, ensure_ascii=False)}\r\n\r\n", status_code=200)


def sse_error_event(code: str, message: str) -> CurlResponse:
    event = {'type': 'response.failed', 'error': {'code': code, 'message': message}}
    return CurlResponse(body=f"event: response.failed\r\ndata: {json.dumps(event, ensure_ascii=False)}\r\n\r\n", status_code=200)


def build_campaign(
    *,
    prior_reviews: int = 174,
    review_grace_sec: float = 60.0,
    save_hook=None,
    token_reason: str | None = None,
    rounds_budget: int = 1,
    has_resource: bool = True,
    study_pages: dict[int, tuple[str, str, str]] | None = None,
):
    saves: list[int] = []
    memory = LiveMemory()
    scene = NS(controls=['w'])
    options = LearningOptions(rounds=rounds_budget)
    revision, strategy = memory.acquire_strategy(scene, options)
    strategy.number = prior_reviews
    strategy.places.append(PRIOR_PROGRESS_PLACE)

    def _archive_save(strat):
        if save_hook is not None:
            save_hook(revision, strat, saves)
        saves.append(strat.number)

    clip = make_clip()
    study = PageStudy()
    if study_pages:
        for fid, img in study_pages.items():
            study.keep(fid, img)
    ep = NS(
        clip=lambda cancel=None: clip,
        frames=clip.samples,
        trails=NS(completed=[]),
        short=NS(controls=['w']),
        resource=NS(name='health') if has_resource else None,
        learned_through=400,
        stats=lambda: {},
    )
    attempt = NS(
        episode=ep,
        tutor=None,
        study=study,
        binding_start=0,
        navigator=NS(close=lambda: []),
        analyst=NS(close=lambda **kw: [], collect_after_play=lambda *a: None),
        evidence=MissionEvidence(None),
        remember=lambda *a: None,
        report=lambda *a: [],
    )
    actor = NS(attempt=attempt, human_guard=NS(session=lambda *a, **kw: nullcontext()))
    result = NS(
        status='max_steps',
        steps_executed=1,
        llm_turns=1,
        summary='offline',
        interrupt_reason=None,
        elapsed_ms=100,
        turn_timings=(),
        trace=[],
    )
    token = NS(
        reason=token_reason,
        is_triggered=bool(token_reason),
        raise_if_triggered=(lambda: (_ for _ in ()).throw(CancellationRequested(token_reason))) if token_reason else (lambda: None),
    )
    c = Campaign.__new__(Campaign)
    c.start = perf_counter()
    c.memory = memory
    c.revision, c.strategy = revision, strategy
    c.archive = NS(path=None, save=_archive_save)
    c.run = NS(goal='offline', token=token, steering=NS(revision=1))
    c.config = NS(review_grace_sec=review_grace_sec, max_steps=None)
    c.options = options
    c.cancel = Event()
    c.scene = scene
    c.bindings = NS(report=lambda *a: dict(updates=[]), save=lambda: None, add_label=lambda *a: None)
    c.loaded = dict(application='a' * 64, prior_reviews=prior_reviews)
    c.rounds, c.lookups = [], []
    c.stop = c.map_path = c.query = None
    c.steps = c.calls = 0
    c.steering = 1
    return c, actor, result, saves, clip


def run_with_transport(
    tmp_path: Path,
    handler,
    *,
    api_style: str = 'chat_completions',
    close_exc: Exception | None = None,
    publish_hook=None,
    extra_patches=(),
    **campaign_kwargs,
):
    provider_cfg = {'type': 'deepseek'} if api_style == 'chat_completions' else {}
    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=provider_cfg)
    if close_exc is not None:
        orig_close = client.close

        def _bad_close():
            orig_close()
            raise close_exc

        client.close = _bad_close

    c, actor, result, saves, _clip = build_campaign(**campaign_kwargs)
    req_index = 0

    def _request(_transport, **kwargs):
        nonlocal req_index
        idx = req_index
        req_index += 1
        return handler(idx, kwargs, c)

    orig_publish = c._publish_review

    def _wrapped_publish(row, state, report):
        publish_hook(c, row, state, report)
        return orig_publish(row, state, report)

    from contextlib import ExitStack

    with ExitStack() as stack:
        stack.enter_context(patch(
            'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
            return_value=NS(base_url='https://example.invalid/v1', headers={'Authorization': SECRET_KEY}),
        ))
        stack.enter_context(patch.object(CurlHttpTransport, 'request', _request))
        stack.enter_context(patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'))
        if publish_hook is not None:
            stack.enter_context(patch.object(c, '_publish_review', _wrapped_publish))
        for p in extra_patches:
            stack.enter_context(p)
        c.complete(actor, result, {}, lambda: client)

    _, restored = c.memory.acquire_strategy(c.scene, c.options)
    payload = dict(
        status=result.status,
        actor_status=result.status,
        summary='offline',
        learning=c.payload(),
        trace=[],
        assistance={},
    )
    brief = handoff(payload, tmp_path)
    detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf8'))
    return c, brief, detail, saves, req_index, restored


def make_loss_clip(old_clip: Clip) -> Clip:
    loss_sample = replace(
        old_clip.samples[1],
        level=0.8,
        loss=Loss(frame=200, at_ms=2000, confirmed_ms=2100, before=1.0, after=0.8),
    )
    return replace(old_clip, samples=(old_clip.samples[0], loss_sample, *old_clip.samples[2:]))
