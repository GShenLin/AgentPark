"""Active FastDesktopActor session registry and tool entrypoint."""
from __future__ import annotations

from functools import partial
import json
import threading
from typing import Any, Literal

from src.config_loader import ConfigLoader
from src.player_teaching import TeachingInbox
from src.runtime_context.agent_runtime_context import get_agent_runtime_context
from src.computer_use_settings import load_computer_use_settings
from src.runtime_cancellation import cancel_source_from_agent, combine_cancel_sources
from src.tool_contracts import current_tool_task, report_tool_progress
from ..contracts import ComputerUseError
from ..realtime.action_space import LiveControl, TrackerConfig
from ..human_guard import HumanInterruptToken
from ..runtime import get_service, owner_for_agent, suspend_direct_session
from .advisory import ParallelAdvisor
from .progress import ProgressLedger
from .reference_search import search_public_references
from .contracts import (
    DEFAULT_FAST_MODEL,
    DEFAULT_FAST_PROVIDER,
    FastActorConfig,
    SteeringQueue,
)
from .loop import FastDesktopActor
from .learning.bindings import profile_folder
from .learning.campaign import Campaign
from .learning.goal_contracts import GoalVerifierSpec
from .learning.receipt import apply_learning_outcome, handoff
from .model_routing import goal_verifier_role, owner_endpoint, route_task
from .gameplay_scope import resolve_gameplay as _resolve_gameplay
from .vision_client import OpenAIResponsesFastVisionClient


class ActiveDesktopRun:
    def __init__(self, goal: str, advisor: ParallelAdvisor | None = None) -> None:
        self.goal = goal
        self.advisor = advisor
        self.token = HumanInterruptToken()
        self.steering = SteeringQueue()
        self.teaching = TeachingInbox()
        self.task_id = getattr(current_tool_task(), 'task_id', None)


_registry_lock = threading.Lock()
_active_runs: dict[str, ActiveDesktopRun] = {}


def register_active_run(key: str, run: ActiveDesktopRun) -> None:
    with _registry_lock:
        previous = _active_runs.get(key)
        if previous is not None:
            previous.token.trigger('replaced_by_new_task', 'Replaced by a newer desktop operation.')
        _active_runs[key] = run


def unregister_active_run(key: str, run: ActiveDesktopRun) -> None:
    with _registry_lock:
        if _active_runs.get(key) is run:
            del _active_runs[key]


def steer_active_run(key: str, instruction: str, *, task_id: str | None = None) -> bool:
    with _registry_lock:
        run = _active_runs.get(key)
        if run is None or run.token.is_triggered or (task_id is not None and task_id != run.task_id):
            return False
        run.steering.push(instruction)
        return True


def update_advisor_references(key: str, task_id: str, notes: str) -> int:
    with _registry_lock:
        run = _active_runs.get(key)
        if run is None or run.token.is_triggered or task_id != run.task_id:
            raise ComputerUseError('No matching active desktop task.')
        if run.advisor is None:
            raise ComputerUseError('Reference notes require a strategy advisor.')
        return run.advisor.replace_references(notes)


def stop_active_run(key: str, reason: str = 'voice_stop', detail: str = 'Stopped by user command.') -> bool:
    with _registry_lock:
        run = _active_runs.get(key)
    if run is None:
        return False
    return run.token.trigger(reason, detail)


def resolve_default_fast_vision() -> tuple[str, str]:
    """Select the lowest-latency configured vision provider/model when caller omits overrides."""
    try:
        providers = ConfigLoader().get_all_providers()
    except Exception:
        return DEFAULT_FAST_PROVIDER, DEFAULT_FAST_MODEL
    if isinstance(providers, dict):
        for pid, cfg in providers.items():
            if not isinstance(cfg, dict):
                continue
            if str(cfg.get('type') or cfg.get('provider') or '').strip().lower() != 'deepseek':
                continue
            models = cfg.get('models') if isinstance(cfg.get('models'), (list, tuple)) else ()
            if cfg.get('model') == 'deepseek-flash' or 'deepseek-flash' in models:
                return str(pid), 'deepseek-flash'
    return DEFAULT_FAST_PROVIDER, DEFAULT_FAST_MODEL


def create_advisor(agent, cfg: FastActorConfig, assistance: str, *, progress_timeout_sec=None, reference_notes='',
                   prior_landmarks: list[str] | None = None, return_landmark: str | None = None,
                   verifier=None, explicit_visual=False):
    if not isinstance(reference_notes, str):
        raise ComputerUseError('reference_notes must be text.')
    if prior_landmarks is not None and (not isinstance(prior_landmarks, list)
            or not all(isinstance(name, str) and name.strip() for name in prior_landmarks)):
        raise ComputerUseError('prior_landmarks must be a list of non-empty landmark descriptions.')
    if return_landmark is not None and (
            not isinstance(return_landmark, str) or return_landmark not in (prior_landmarks or ())):
        raise ComputerUseError('return_landmark must match an entry in prior_landmarks.')
    if assistance not in ('auto', 'off', 'parallel'):
        raise ComputerUseError('assistance must be auto, off or parallel.')
    if assistance == 'off' or (assistance == 'auto' and (cfg.mode == 'guide' or cfg.max_steps == 1)):
        return None, {'mode': 'off'}
    verifier = verifier or owner_endpoint(agent)
    if verifier is None:
        if assistance == 'parallel':
            raise ComputerUseError('Parallel assistance requires a configured verifier or an owning agent model.')
        return None, {'mode': 'unavailable', 'reason': 'missing_owner_model'}
    provider, model = verifier.provider, verifier.model
    client = verifier.client(OpenAIResponsesFastVisionClient, cfg)
    ledger = ProgressLedger(progress_timeout_sec, prior_landmarks=tuple(prior_landmarks or ()),
                            return_landmark=return_landmark)
    advisor = ParallelAdvisor(client, share_image=explicit_visual or (provider == cfg.provider_id and model == cfg.model),
                              progress=ledger, reference_notes=reference_notes)
    return advisor, {'mode': 'parallel', 'provider_id': provider, 'model': model}


def dispatch_fast_task(
    *,
    goal: str,
    controls: Literal['all'] | list[LiveControl] | None = None,
    window_hint: str = '',
    observation_id: str | None = None,
    area: dict | None = None,
    anchor: dict | None = None,
    status_region: dict | None = None,
    max_steps: int | None = None,
    provider_id: str = '',
    model: str = '',
    mode: str = 'drive',
    scope: str = 'desktop',
    assistance: str | None = None,
    progress_timeout_sec: int | None = None,
    reference_notes: str = '',
    reference_query: str = '',
    prior_landmarks: list[str] | None = None,
    return_landmark: str | None = None,
    gameplay: dict | None = None,
    learning: dict | None = None,
    agent: Any = None,
) -> str:
    try:
        if agent is None:
            raise ComputerUseError('start_desktop_task requires an owning agent session.')
        if not isinstance(goal, str) or not goal.strip():
            raise ComputerUseError('goal must be a non-empty string.')
        if not isinstance(reference_query, str) or (reference_query and not reference_query.strip()):
            raise ComputerUseError('reference_query must be a public question or the empty string.')
        if progress_timeout_sec is not None and (type(progress_timeout_sec) is not int or progress_timeout_sec < 1):
            raise ComputerUseError('progress_timeout_sec must be a positive integer.')
        if mode not in ('drive', 'background', 'guide'):
            raise ComputerUseError('mode must be one of drive, background, or guide.')
        if scope not in ('desktop', 'window'):
            raise ComputerUseError('scope must be desktop or window.')
        if current_tool_task() is None:
            raise ComputerUseError('start_desktop_task requires an agent-owned background tool task.')
        settings = load_computer_use_settings()
        route = route_task(settings, agent, mode=mode, assistance=assistance, learning=learning,
                           controls=controls, gameplay=gameplay, reference_query=reference_query,
                           progress_timeout_sec=progress_timeout_sec, provider_id=provider_id, model=model,
                           automatic=resolve_default_fast_vision)
        roles, options, progress_timeout_sec = route.roles, route.learning, route.progress_timeout_sec
        complex_mode, primary = 'director' in roles, roles['actor']
        assistance = 'parallel' if complex_mode else 'off'
        owner = owner_for_agent(agent)
        service = get_service()
        cancel = cancel_source_from_agent(agent)
        gameplay_scope, remaining_hint = _resolve_gameplay(
            service=service,
            owner=owner,
            cancel=cancel,
            window_hint=window_hint,
            gameplay=gameplay,
            controls=controls,
            observation_id=observation_id,
            area=area,
            anchor=anchor,
            status_region=status_region,
            tracker=TrackerConfig(backend=settings.tracker_backend if complex_mode else 'correlation', coast_ms=settings.coast_ms,
                                  pitch_enabled=settings.pitch_enabled, auto_calibrate=settings.auto_calibrate,
                                  stuck_detection=settings.stuck_detection, threat_detection=complex_mode and settings.threat_detection),
        )
        if gameplay_scope and mode != 'drive':
            raise ComputerUseError('Gameplay controls require drive mode.')
        effective_scope = 'window' if (mode == 'background' or gameplay_scope is not None) else scope
        cfg = FastActorConfig(
            review_grace_sec=settings.review_grace_sec,
            provider_id=primary.provider, model=primary.model, reasoning_effort=primary.effort,
            enable_hud=settings.enable_hud, use_websocket=settings.use_websocket, stream_steps=settings.stream_steps,
            max_steps=(settings.game_steps if gameplay_scope and gameplay_scope.live else settings.desktop_steps)
            if max_steps is None else max(1, int(max_steps)),
            mode=mode,
            scope=effective_scope,
        )
        if options and not (gameplay_scope and gameplay_scope.live):
            raise ComputerUseError('Learning requires continuous gameplay.')
        make_advisor = partial(create_advisor, agent, cfg, assistance, progress_timeout_sec=progress_timeout_sec,
                               reference_notes=reference_notes, prior_landmarks=prior_landmarks,
                               return_landmark=return_landmark, verifier=roles.get('verifier'),
                               explicit_visual=settings.verifier.source == 'custom')
        advisor, metadata = make_advisor()
        if (reference_notes or reference_query or prior_landmarks) and not advisor:
            raise ComputerUseError('Reference material and prior landmarks require a strategy advisor.')
        if (options or progress_timeout_sec is not None) and not (advisor and advisor.share_image):
            raise ComputerUseError('Verified progress requires parallel image verification. Select Actor or a custom visual verifier.')
        client = primary.client(OpenAIResponsesFastVisionClient, cfg)
        actor = FastDesktopActor(service, client, config=cfg)
        if gameplay_scope and gameplay_scope.live:
            previous = None if options else getattr(agent, '_computer_use_live_memory', None)
            if previous is None:
                agent._computer_use_live_memory = actor.live_memory
            else:
                actor.live_memory = previous
        run = ActiveDesktopRun(goal.strip(), advisor)
        prior_stop, prior_detail, release_handed_off_hud = suspend_direct_session(
            owner, keep_hud=cfg.enable_hud
        )
        if prior_stop:
            run.token.trigger(prior_stop, prior_detail)
        director = None
        terminal = ('failed', '')
        register_active_run(owner, run)
        try:
            if options:
                run.teaching.bind(get_agent_runtime_context(agent))
            campaign = (Campaign(options, cfg, run, cancel, actor, gameplay_scope, owner, profile_folder(agent))
                        if options else None)
            goal_verifier = None
            if campaign:
                gv_role, gv_ep = goal_verifier_role(roles)
                goal_verifier = GoalVerifierSpec(
                    factory=partial(gv_ep.client, OpenAIResponsesFastVisionClient, cfg),
                    descriptor=dict(role=gv_role, **gv_ep.describe()),
                )
            research = None
            if 'research' in roles:
                source = roles['research']
                research = partial(search_public_references, provider_id=source.provider,
                                   provider_config=source.provider_config())
            if complex_mode:
                from .mission_agent import build_director
                from .learning.library import project_root
                identity = campaign.bindings.application if campaign else (remaining_hint or owner)
                indexer = (partial(roles['planner'].client, OpenAIResponsesFastVisionClient, cfg)
                           if options and options.public_guide else None)
                director = build_director(settings, route, run.goal, project_root(), identity,
                                          run.token.combine(cancel), research, indexer)
            while True:
                if director:
                    advisor.director, advisor.director_token = director, run.token
                    director.activity.phase('starting', number=director.index+1)
                if campaign:
                    reviewer = partial(roles['review'].client, OpenAIResponsesFastVisionClient, cfg)
                    planner = partial(roles['planner'].client, OpenAIResponsesFastVisionClient, cfg)
                    campaign.prepare(actor, reviewer, research, planner=planner,
                                     timing_actor=partial(primary.client, OpenAIResponsesFastVisionClient, cfg),
                                     external_search=bool(options.public_questions or (reference_query and not campaign.rounds)))
                report_tool_progress({'state': 'controlling', 'steerable': True}, request_report=True)
                if reference_query and (not campaign or not campaign.rounds):
                    advisor.start_research(partial(research, query=reference_query),
                                           cancel=combine_cancel_sources(cancel, run.token.signal))
                result = actor.run(
                    owner=owner, goal=goal.strip(), window_hint=remaining_hint,
                    upstream_cancel=campaign.cancel if campaign else cancel,
                    interrupt_token=run.token, steering_queue=run.steering, advisor=advisor,
                    **({'gameplay': gameplay_scope} if gameplay_scope else {}),
                )
                if director:
                    director.activity.phase('reviewing', reason=result.status if hasattr(result, 'status') else '')
                    director.activity.mark('actor', 'waiting', 'released')
                    if campaign:
                        director.activity.mark('review', 'working', 'replay')
                    director.close()
                if advisor:
                    metadata.update(advisor.close())
                    run.advisor = advisor = None
                if director:
                    director.activity.release_workers()
                if not campaign:
                    if director and director.recent and not director.cancel.is_set() and result.status in ('completed','stalled'):
                        director.review(None, dict(status=result.status, summary=result.summary))
                    break
                campaign.complete(actor, result, metadata, reviewer, goal_verifier)
                if director and campaign.rounds:
                    director.activity.mark('review', 'ready', 'reviewed', campaign.rounds[-1].get('summary') or '')
                if director and result.interrupt_reason == 'foreground_changed':
                    director.reset_round()
                if director and not director.cancel.is_set() and result.interrupt_reason != 'foreground_changed' and (
                        campaign.stop in (None, 'round_budget', 'no_new_experiment', 'repeated_stall',
                                          'repeated_experiment', 'goal_not_met', 'goal_verified')):
                    director.finish_round(campaign, actor.attempt.episode)
                if campaign.stop:
                    break
                gameplay_scope = campaign.refresh(gameplay_scope)
                if gameplay_scope is None:
                    break
                advisor, metadata = make_advisor()
                run.advisor = advisor
                actor.vision_client = primary.client(OpenAIResponsesFastVisionClient, cfg)
            if director:
                outcome = campaign.stop if campaign else result.status
                if outcome == 'goal_verified' or (not campaign and outcome == 'completed'):
                    terminal = ('finished', outcome)
                elif outcome in ('cancelled', 'stopped', 'interrupted_by_user', 'director_pause', 'needs_confirmation'):
                    terminal = ('stopped', outcome)
                else:
                    terminal = ('failed', outcome or 'blocked')
        finally:
            if director:
                try:
                    director.close()
                finally:
                    director.activity.finish(*terminal)
            run.teaching.close()
            if getattr(actor, 'attempt', None) and actor.attempt.tutor:
                actor.attempt.tutor.stop.set()
            if getattr(actor, 'attempt', None) and actor.attempt.navigator:
                actor.attempt.navigator.close()
            if getattr(actor, 'attempt', None) and actor.attempt.analyst:
                actor.attempt.analyst.close()
            unregister_active_run(owner, run)
            release_handed_off_hud()
            if advisor:
                advisor.close()
        payload = dict(result.to_tool_payload(), assistance=metadata)
        payload['computer_use'] = dict(models={k: v.describe() for k, v in roles.items() if v},
                                       max_steps=cfg.max_steps,
                                       assistance=assistance, learning=bool(options))
        payload['computer_use']['complex_mission'] = complex_mode
        if director:
            payload['computer_use']['director'] = director.summary()
        if gameplay_scope and gameplay_scope.live:
            payload['computer_use']['game_controls'] = list(gameplay_scope.controls)
            payload['computer_use']['tracking'] = gameplay_scope.tracker.model_dump(exclude={'temporal_frames'})
        if campaign:
            payload['learning'] = campaign.payload()
            payload = apply_learning_outcome(payload)
            if 'loaded' in payload['learning'] and campaign.archive.path:
                payload = handoff(payload, campaign.archive.path.parent.parent)
        return json.dumps(payload, ensure_ascii=False)
    except ComputerUseError as exc:
        return json.dumps({'status': 'error', 'error': str(exc)}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'status': 'exception', 'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False)
