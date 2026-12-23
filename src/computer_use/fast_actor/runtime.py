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
from ..realtime.action_space import LIVE_ALL_CONTROLS, LiveControl, TrackerConfig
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
from .model_routing import actor_endpoint, auxiliary, goal_verifier_role, learning_options, owner_endpoint
from .gameplay import Gameplay, select_live_area, select_static_anchor
from .prompt import _match_window
from ..realtime.policy import Box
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


def _resolve_gameplay(
    *,
    service,
    owner: str,
    cancel,
    window_hint: str,
    gameplay: dict | None,
    controls: Literal['all'] | list[LiveControl] | None,
    observation_id: str | None,
    area: dict | None,
    anchor: dict | None,
    status_region: dict | None,
    tracker: TrackerConfig | None = None,
) -> tuple[Gameplay | None, str]:
    """Resolve an explicit or one-step live gameplay scope. Returns (scope, remaining_window_hint)."""
    if gameplay is not None and controls is not None:
        raise ComputerUseError('Supply either controls or gameplay, not both.')
    if gameplay is None and controls is None:
        return None, window_hint

    if controls == 'all':
        controls = list(LIVE_ALL_CONTROLS)
    elif controls is not None and not isinstance(controls, list):
        raise ComputerUseError('Live controls must be "all" or a list of game controls.')
    raw = dict(gameplay) if gameplay is not None else {
        'observation_id': observation_id,
        'area': area,
        'anchor': anchor,
        'controls': controls,
        'continuous': True,
        'status_region': status_region,
    }
    if raw.get('observation_id') and gameplay is None:
        # The top-level controls shortcut tolerates stale/non-foreground observation_id or co-passed window_hint
        # by gracefully refreshing the target window instead of aborting on startup.
        try:
            service.actor_reference(owner, raw, cancel)
            window_hint = ''
        except ComputerUseError:
            raw['observation_id'] = None

    if not raw.get('observation_id'):
        windows = service.call('list_windows', owner, {}, cancel)['windows']
        target = _match_window(windows, window_hint)
        if target is None:
            raise ComputerUseError(
                f'No visible window matched {window_hint!r}.' if window_hint else 'No foreground target window found.'
            )
        activated = False
        if not target.get('is_foreground'):
            service.call('activate_window', owner, {'window': target}, cancel)
            target = dict(target, is_foreground=True)
            activated = True
        state = service.call(
            'get_window_state',
            owner,
            {
                'window': target,
                'include_screenshot': True,
                'capture_mode': 'window',
                'include_related': False,
                'settle_mode': 'fixed' if activated else 'none',
                'settle_ms': 80 if activated else 0,
                'image_profile': 'fast',
            },
            cancel,
        )
        raw['observation_id'] = state['observation_id']
        window_hint = ''
    elif window_hint:
        raise ComputerUseError('Use the exact gameplay observation_id without window_hint.')

    _, ref = service.actor_reference(owner, raw, cancel)
    if raw.get('area') is None:
        raw['area'] = select_live_area(ref).model_dump()
    # Live continuous mode uses HWND-locked WGC + 125Hz native focus/bounds verification when anchor is omitted,
    # avoiding brittle guesses on fullscreen 3D scenes where top pixels are moving sky/walls.
    if raw.get('anchor') is None and raw.get('continuous') is False:
        area_box = Box.model_validate(raw['area'])
        raw['anchor'] = select_static_anchor(ref, area_box).model_dump()
    if tracker is not None:
        raw['tracker'] = tracker
    return Gameplay.model_validate(raw), window_hint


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
        assistance = settings.assistance if assistance is None else assistance
        if progress_timeout_sec is None and assistance != 'off' and mode != 'guide':
            progress_timeout_sec = settings.progress_timeout_sec
        is_live = controls is not None or (isinstance(gameplay, dict) and (
            gameplay.get('continuous') if gameplay.get('continuous') is not None else not gameplay.get('cue_id')))
        options = learning_options(settings, learning, live=is_live and mode == 'drive')
        primary = actor_endpoint(settings.actor, agent, provider_id.strip(), model.strip(), resolve_default_fast_vision)
        roles = {'actor': primary}
        if assistance != 'off' and not (assistance == 'auto' and (mode == 'guide' or max_steps == 1)):
            roles['verifier'] = auxiliary(settings.verifier, agent, primary, learning=bool(options))
        if options:
            for name in ('planner', 'review'):
                roles[name] = auxiliary(getattr(settings, name), agent, primary)
        if reference_query or (options and options.public_questions):
            roles['research'] = auxiliary(settings.research, agent, primary)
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
            tracker=TrackerConfig(backend=settings.tracker_backend, coast_ms=settings.coast_ms,
                                  pitch_enabled=settings.pitch_enabled, auto_calibrate=settings.auto_calibrate,
                                  stuck_detection=settings.stuck_detection, threat_detection=settings.threat_detection),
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
            while True:
                if campaign:
                    reviewer = partial(roles['review'].client, OpenAIResponsesFastVisionClient, cfg)
                    planner = partial(roles['planner'].client, OpenAIResponsesFastVisionClient, cfg)
                    campaign.prepare(actor, reviewer, research, planner=planner,
                                     timing_actor=partial(primary.client, OpenAIResponsesFastVisionClient, cfg),
                                     external_search=bool(reference_query and not campaign.rounds))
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
                if advisor:
                    metadata.update(advisor.close())
                    run.advisor = advisor = None
                if not campaign:
                    break
                campaign.complete(actor, result, metadata, reviewer, goal_verifier)
                if campaign.stop:
                    break
                gameplay_scope = campaign.refresh(gameplay_scope)
                if gameplay_scope is None:
                    break
                advisor, metadata = make_advisor()
                run.advisor = advisor
                actor.vision_client = primary.client(OpenAIResponsesFastVisionClient, cfg)
        finally:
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
