"""One gameplay session. Remote decisions publish policies, never input events."""
from __future__ import annotations

import json
from time import perf_counter

from pydantic import ValidationError

from src.providers.provider_errors import ProviderTransportError
from src.runtime_cancellation import CancellationRequested, combine_cancel_sources, raise_if_cancel_requested
from src.tool_contracts import report_tool_progress
from ..contracts import ComputerUseError
from ..realtime.combat_observation import explicit_combat_intent
from ..realtime.drive import Drive, DriveScheduler, LIVE_FRAME_GAP_TOLERANCE
from ..realtime.engine import ReflexEngine
from ..realtime.icon_watch import IconCatalog
from ..realtime.neural_tracker import UntrackableTarget, warm_cached_tracker
from ..realtime.policy import Tuning
from . import reflex
from .live_prompt import runtime_prompt
from .live import Decision, LiveDecisionError
from .live_diagnostics import LiveFrameRecorder
from .live_observation import ObservationHistory, entry_context
from .navigation_evidence import local_detour_applies
from .route_alignment import align_route, suspend_open_loop_travel
from .route_memory import RouteView
from .terrain import TerrainGuide
from .route_watch import RouteWatch
from .spatial import MapMemory
from .vision_response import VisualResponseError, VisualStreamError, can_review_new_frame, transport_label


class LivePlan:
    def __init__(self, view, client, goal, steering, budget, trace, hud, *, pause_token=None):
        self.view, self.client, self.budget = view, client, budget
        self.trace, self.hud = trace, hud
        self.pause_token = pause_token
        self.advisor = self.attempt = None
        self.debrief_requested = False
        self.goal_claim: dict | None = None
        self.goal, self.steering = goal, steering
        self.advice_scope = (object(),)
        self.prompt = (f'Goal: {goal}\nUser steering: {steering}\n'
                       f'Authorized: {view.scope.controls}. Stay inside the authorized game window.')
        self.completed = self.calls = 0
        self.metrics = self.failure = self.last_evidence = None
        self.status, self.summary = 'blocked', 'Continuous control stopped before visual confirmation.'
        self.inference_ms = []
        self.observations = ObservationHistory(view)
        self.terrain = None
        self.route_watch = None
        self.policy_ready_ms = []
        self.expired_plans = []
        self.records = ()
        self.maps = MapMemory()
        self.routes = None
        self.map_observations = []
        self.recorder: LiveFrameRecorder | None = None
        self.proposed = {}
        self.recalled = []
        self.reserved_cues = []
        self.available_cues = []
        self.reserve_changed = False
        self.icons = IconCatalog()
        self.learned_icons = []

    @property
    def outcome(self):
        if isinstance(self.failure, (ProviderTransportError, VisualStreamError)):
            return 'transport_error'
        return 'blocked' if self.status in ('blocked', 'error') else 'accepted'

    def _trace_decision(self, frame, engine, images, decision, drive, state, *, policy, disposition):
        trace_rec = self.attempt.episode.trace_recorder if (self.attempt and self.attempt.episode) else None
        if trace_rec is None:
            return
        area = getattr(self.view.scope, 'area', None)
        viewport = (
            (int(area['width']), int(area['height']))
            if isinstance(area, dict)
            else (int(area.width), int(area.height))
        ) if area is not None else None
        trace_rec.enqueue_decision(
            frame_seq=frame.seq,
            at_ms=round((frame.captured - engine.origin) * 1000),
            decided_ms=round((perf_counter() - engine.origin) * 1000),
            policy=policy,
            disposition=disposition,
            b64_jpeg=images[-1][2],
            decision_kind=decision.kind,
            summary=decision.summary,
            state=state,
            raw_drive=drive,
            inference_ms=self.inference_ms[-1] if self.inference_ms else None,
            viewport=viewport,
        )

    def _review(self, engine, detector):
        self._active_review = None
        try:
            self._run_review_loop(engine, detector)
        finally:
            review = self._active_review
            self._active_review = None
            if review is not None and engine.scheduler is not None:
                with engine.condition:
                    engine.scheduler.visual.clear_review(review)

    def _run_review_loop(self, engine, detector):
        generation = previous = 0
        retrying = False
        schema_retries = 0
        schema_hint = ''
        rejected_target = ''
        prior_watch = None
        tracker_warmed = False
        while self.calls < self.budget:
            if self._active_review is not None and engine.scheduler is not None:
                with engine.condition:
                    engine.scheduler.visual.clear_review(self._active_review)
                self._active_review = None
            if self.pause_token is not None:
                self.pause_token.wait_if_paused(engine.cancel)
            frame, invalidated, state, motion = self.observations.next_frame(engine, previous)
            self._active_review = invalidated
            previous = frame.seq
            with engine.condition:
                writer = engine.scheduler
                short = self.attempt.episode.short if (self.attempt and self.attempt.episode) else writer.short
                captured_in_combat = bool(
                    writer.policy_combat
                    or writer.reactions.gauge_fired
                    or explicit_combat_intent(writer.drive)
                    or (short is not None and (short.combat_active or short.guard is not None))
                    or (writer.pending_source is not None and writer.pending_source[1])
                )
            if captured_in_combat:
                state['combat_active'] = True
            observed = self.observations.observe(frame, state, motion, self.observations.sweep)
            images, sample = observed.images, observed.motion
            measuring, controls = observed.measuring, observed.controls
            started = perf_counter()
            location = self.maps.latest()
            if location is not None and not self.map_observations:
                location['before_attempt'] = True
            armed = self.proposed.get(state.get('armed_entry'))
            policies = entry_context(self.records, armed, self.reserved_cues, self.available_cues)
            current = self.observations.describe(frame, state, self.inference_ms)
            prompt = f'{self.prompt}{policies}\n{current}\nRecent reviews: {self.trace[-3:]}'
            if self.icons.names():
                prompt += f'\nAvailable local icon_watch examples: {json.dumps(self.icons.names(), ensure_ascii=False)}.'
            if prior_watch:
                prompt += '\nPrevious icon_watch for reuse_icons=true: ' + prior_watch.model_dump_json(exclude_defaults=True)
            if location and not measuring:
                prompt += '\nLast map observation (historical): ' + json.dumps(location, ensure_ascii=False)
            raise_if_cancel_requested(engine.cancel)
            if invalidated.is_set():
                continue
            self.calls += 1
            cancel = combine_cancel_sources(engine.cancel, invalidated)
            if self.advisor:
                route = RouteView.capture(frame.pixels, state) if self.routes and not measuring else None
                prompt += self.advisor.consult(scope=self.advice_scope, goal=self.goal, steering=self.steering, route=route,
                                               trace=self.trace, images=images, cancel=cancel, live=True,
                                               frame_stamp=(frame.seq, round((frame.captured-engine.origin)*1000)),
                                               controls=controls, motion=sample, attempts=list(self.observations.attempts)[-5:],
                                               player_assisted=state.get('player_assisted', False),
                                               player_actions=state.get('player_actions'),
                                               measuring=measuring, location=location, sensors={k: state[k] for k in (
                                                   'recent_reactions', 'active_reaction', 'chunk_waits', 'policy_timing', 'lowest_verified_fill',
                                                   'bar_levels', 'cue_diagnostics', 'resource_states', 'withheld_states', 'feature_motion', 'cue_sources', 'without_drop', 'remaining_index',
                                                   'gauge_region', 'anchored_fill', 'additional_gauges', 'recent_icons',
                                                   'previous_gauge_loss', 'visual_events', 'priority_skips') if k in state})
            decision = drive = patch = branch = None
            local_obstruction = False
            learning = {}
            if self.attempt:
                extra, learning = self.attempt.prompt(frame, engine, self.advisor, images[-1], location=location,
                                                      player_assisted=state.get('player_assisted', False),
                                                      player_actions=state.get('player_actions'),
                                                      actor_actions=state.get('actor_actions'),
                                                      withheld=state.get('withheld'))
                prompt += extra
            navigating = state.get('stillness_detection') and not (captured_in_combat or measuring)
            terrain_hint = ''
            if (self.terrain and navigating and not state.get('player_assisted')
                    and not state.get('active_reaction') and not state.get('interrupted_policy')):
                terrain_hint = self.terrain.review(frame.seq, images[-1], state,
                                                   directions=engine.scheduler.directions,
                                                   controls=self.view.scope.controls)
                prompt += terrain_hint
                prompt += self.route_watch.guidance(state, self.view.scope.area.width)
            if (not captured_in_combat and not measuring and 'move_relative' in self.view.scope.controls
                    and len(self.view.scope.controls) > 1):
                prompt += ('\nCheck near-field clearance before choosing a distant landmark. If already '
                           'against a barrier, first create space with a bounded move on safe ground. '
                           'When exploring a fork, track one opening with plain forward travel. '
                           'Offer other equally safe passages as top-level alternate_exits. '
                           'Use distinct textured boxes in this image. Omit alternatives for a required route. '
                           'If a path ends, retrace to the last fork with untried exits and verify it visually.')
            recovery = self.observations.recovery if navigating else None
            can_inspect = bool(recovery and recovery.retries and self.attempt and not armed
                               and self.view.scope.area and 'move_relative' in self.view.scope.controls)
            if can_inspect:
                prompt += ('\nA centered aim_x on another plain forward hold may trigger one stationary side look on '
                           'another collision. Use a specific detour or turn to choose the view yourself.')
            prompt = runtime_prompt(prompt, traversal=bool(recovery and not recovery.guidance
                                    and not (terrain_hint and state.get('travel') == 'stopped_on_stillness')),
                                    schema_hint=schema_hint, schema_retries=schema_retries)
            if rejected_target:
                prompt += rejected_target
            director = getattr(self.advisor, 'director', None)
            if director:
                activity = getattr(director, 'activity', None)
                if activity:
                    activity.phase('running')
                    activity.mark('actor', 'working', 'thinking', frame=frame.seq, log=False)
                if self.attempt and director.settings.ov25_observer:
                    from .ov25 import scene_context
                    prompt += scene_context(director, self.attempt.episode)
                prompt += director.operator_checkpoint(persistent=bool(self.attempt))
            inspection = 0
            alignment = None
            choice = None
            try:
                decision = self.client.decide_live(prompt_text=prompt, images=images,
                                                   controls=self.view.scope.controls, cancel=cancel,
                                                   **(dict(saved_cues=True) if self.available_cues else {}),
                                                   **(dict(records=len(self.records)) if self.records else {}),
                                                   **learning)
                if not invalidated.is_set():
                    if decision.kind == 'debrief' and generation == 0:
                        raise LiveDecisionError(
                            'Cannot debrief on the opening frame before any action in this attempt; '
                            'previous-round defeat is historical. Emit a drive policy to play.'
                        )
                    if decision.reuse_intercept:
                        if not self.attempt or not self.attempt.reusable_intercept:
                            raise LiveDecisionError('No current intercept to renew.')
                        decision = decision.model_copy(update=dict(
                            intercept=self.attempt.reusable_intercept, reuse_intercept=False))
                    drive = decision.resolve(self.records, self.available_cues, self.reserved_cues,
                                             armed=armed, prior_watch=prior_watch)
                    if self.attempt:
                        if (decision.if_obstructed and not captured_in_combat and not measuring
                                and local_detour_applies(self.observations.blocked_keys, decision, drive,
                                                        self.attempt.directions)):
                            local_obstruction = self.observations.same_view(engine.latest_frame)
                        drive, branch = self.attempt.resolve(
                            decision, drive, self.view.scope, self.advisor, self.advice_scope,
                            local_obstruction=local_obstruction)
                    elif (decision.kind == 'debrief' or decision.lesson or decision.used_advice
                          or decision.guard or decision.move_counters or decision.adopt_counters
                          or decision.trial or decision.intercept or decision.on_loss or decision.arm_now
                          or decision.if_obstructed or decision.study_controls):
                        raise LiveDecisionError('No learning attempt is active.')
                    if drive and drive.on_no_depletion and not drive.on_gauge and not measuring:
                        raise LiveDecisionError('An existing measured goal or on_gauge.depletion_step is required.')
                    if drive and drive.travel and drive.view == 'track' and not (captured_in_combat or measuring):
                        drive, choice = self.observations.exploration.plan(
                            decision, drive, frame, images[-1], detector, engine.scheduler.directions.forward)
            except CancellationRequested:
                raise_if_cancel_requested(engine.cancel)
                if not invalidated.is_set():
                    raise
                decision = drive = None
            except (ValidationError, LiveDecisionError, VisualResponseError) as exc:
                raise_if_cancel_requested(engine.cancel)
                if invalidated.is_set():
                    decision = drive = None
                elif self.calls >= self.budget or schema_retries >= 5:
                    raise
                else:
                    if isinstance(exc, ValidationError):
                        parts = []
                        for err in exc.errors()[:3]:
                            loc_tuple = err.get('loc', ())
                            loc = '.'.join(str(x) for x in loc_tuple)
                            msg = err.get('msg', 'invalid')
                            if (err.get('type') == 'extra_forbidden' and len(loc_tuple) == 2
                                    and loc_tuple[0] == 'drive' and str(loc_tuple[1]) in Decision.model_fields):
                                field = loc_tuple[1]
                                parts.append(f'drive.{field}: move "{field}" to TOP LEVEL (sibling of drive), NOT inside drive')
                            elif (err.get('type') == 'extra_forbidden' and len(loc_tuple) == 1
                                    and str(loc_tuple[0]) in Drive.model_fields):
                                field = loc_tuple[0]
                                parts.append(f'{field}: move "{field}" INSIDE drive={{...}}, NOT at top level')
                            elif (err.get('type') == 'extra_forbidden' and len(loc_tuple) == 2
                                    and loc_tuple[0] == 'drive' and str(loc_tuple[1]) in ('preempt_movement', 'steps', 'repeat', 'repeat_from_ms')):
                                field = loc_tuple[1]
                                parts.append(f'drive.{field}: move "{field}" INSIDE drive.chunk={{...}}, NOT directly on drive')
                            elif err.get('type') == 'extra_forbidden':
                                parts.append(f'{loc}: remove unsupported key "{loc}"')
                            else:
                                parts.append(f'{loc}: {msg}' if loc else msg)
                        schema_hint = '; '.join(parts)[:300]
                    else:
                        schema_hint = str(exc)[:300]
                    self.trace.append(f'frame {frame.seq} schema_retry: {schema_hint}')
                    schema_retries += 1
                    # A malformed replacement cannot revoke the last validated policy.
                    # Its existing deadlines, visual interrupts and stop rules remain active.
                    continue
            except (ProviderTransportError, VisualStreamError) as exc:
                # No game input is replayed. Drop the policy and review a fresh frame after a transient fault.
                raise_if_cancel_requested(engine.cancel)
                if invalidated.is_set():
                    decision = drive = None
                elif retrying or not can_review_new_frame(exc) or self.calls >= self.budget:
                    raise
                else:
                    self.trace.append(f'{transport_label(exc)}. Releasing controls for a fresh visual review.')
                    retrying = True
                    drive = Drive(view='pan', keys=[])
            finally:
                self.inference_ms.append(round((perf_counter()-started)*1000))
            raise_if_cancel_requested(engine.cancel)
            if decision is not None:
                retrying = False
                schema_retries = 0
                schema_hint = ''
            catalog = self.icons
            if decision and decision.remember_icons and not invalidated.is_set():
                catalog = detector.learn_icons(frame, catalog, decision.remember_icons)
            if drive and not invalidated.is_set():
                drive.authorize(self.view.scope)
                if can_inspect and decision:
                    area = self.view.scope.area
                    width = area['width'] if isinstance(area, dict) else area.width
                    yaw = recovery.inspection_yaw(decision, drive, state,
                                                  directions=self.attempt.directions, width=width)
                    if yaw and self.observations.same_view(engine.latest_frame):
                        inspection = yaw
                if decision and decision.menu_control:
                    if not self.observations.same_view(engine.latest_frame, menu_frame=frame):
                        self.trace.append(f'frame {frame.seq} menu view changed, discarding tap')
                        continue
                if decision and not (inspection or branch or state.get('player_assisted')):
                    if drive.view == 'track' and drive.travel and not tracker_warmed:
                        warm_cached_tracker(detector.tracker_cfg.backend)
                        tracker_warmed = True
                    alignment = align_route(frame, engine.latest_frame, detector, drive, decision,
                                            in_combat=captured_in_combat or measuring)
                if not alignment or not alignment.expired(perf_counter()):
                    if alignment:
                        drive = alignment.drive
                    try:
                        patch = detector.prepare(alignment.frame if alignment else frame, drive, catalog=catalog,
                                                 **(dict(inspection_yaw=inspection) if inspection else {}))
                    except UntrackableTarget as exc:
                        raise_if_cancel_requested(engine.cancel)
                        if self.calls >= self.budget:
                            raise
                        self.trace.append(f'frame {frame.seq} rejected before dispatch: {exc}')
                        rejected_target = (
                            f'\nPrevious proposal was not dispatched. {exc} '
                            'Recheck the current surface, including any open panel. Select another feature '
                            'or a safe action that needs no tracking. Do not assume the previous move happened.'
                        )
                        continue
                    rejected_target = ''
                    if alignment and drive.target:
                        patch = alignment.preserve_approach_scale(patch)
            if decision and decision.map_view and not invalidated.is_set() and not engine.cancel.is_set():
                self.observations.exploration.reset()
                event = self.maps.observe(decision.map_view, images[-1][2])
                self.map_observations.append(dict(event, frame=frame.seq))
            with engine.condition:
                if engine.cancel.is_set():
                    return
                if engine.awaiting_foreground:
                    engine.scheduler.visual.clear_review(invalidated)
                    self._active_review = None
                    self.trace.append(f'frame {frame.seq} paused: awaiting foreground window')
                    continue
                if invalidated.is_set():
                    engine.scheduler.visual.clear_review(invalidated)
                    self._active_review = None
                    engine.scheduler.reviews_discarded += 1
                    self.trace.append(f'frame {frame.seq} superseded by {engine.scheduler.visual.superseded_by}')
                    continue
                combat_plan = explicit_combat_intent(
                    drive,
                    decision=decision,
                    measuring=measuring,
                )
                obs_dependent = bool(
                    combat_plan
                    or (captured_in_combat and (drive is None or not drive.travel))
                )
                if drive and decision:
                    cause = engine.scheduler.visual.expired(frame.seq, measuring=measuring,
                                                            tracking=drive.view == 'track',
                                                            combat=obs_dependent)
                    if not cause and alignment:
                        cause = alignment.expired(perf_counter())
                        if cause and suspend_open_loop_travel(engine.scheduler):
                            self.trace.append(f'frame {frame.seq} suspended prior untracked travel')
                    if cause:
                        engine.scheduler.visual.clear_review(invalidated)
                        self._active_review = None
                        engine.scheduler.reviews_discarded += 1
                        age = round((perf_counter()-frame.captured)*1000)
                        self.expired_plans.append(dict(frame=frame.seq, age_ms=age, reason=cause,
                                                       latest_frame=engine.latest_frame.seq if engine.latest_frame else None))
                        self.trace.append(f'frame {frame.seq} proposal expired: {cause}, reobserve now')
                        continue
                if decision is not None:
                    if alignment and drive.target:
                        self.trace.append(f'frame {frame.seq} waypoint rechecked at {alignment.frame.seq}: '
                                          f'{drive.target.model_dump_json()}')
                    if local_obstruction and branch:
                        self.trace.append(f'frame {frame.seq} local obstruction: selected if_obstructed')
                    self.trace.append(f'frame {frame.seq} {decision.kind}: {decision.summary}')
                    if director:
                        director.acknowledge(frame.seq, decision)
                        if activity:
                            activity.mark('actor', 'ready', 'decision', decision.summary, frame=frame.seq,
                                          latency=self.inference_ms[-1] if self.inference_ms else None)
                    if self.recorder is not None:
                        area = getattr(self.view.scope, 'area', None)
                        self.recorder.record(
                            frame_seq=frame.seq,
                            at_ms=round((frame.captured - engine.origin) * 1000),
                            b64_jpeg=images[-1][2],
                            decision_kind=decision.kind,
                            summary=decision.summary,
                            state=state,
                            raw_drive=drive,
                            inference_ms=self.inference_ms[-1] if self.inference_ms else None,
                            viewport=(
                                (int(area['width']), int(area['height']))
                                if isinstance(area, dict)
                                else (int(area.width), int(area.height))
                            ) if area is not None else None,
                        )
                    if decision.remember_icons:
                        self.icons = catalog
                        self.learned_icons.extend(i.name for i in decision.remember_icons)
                    if decision.reserve_cues:
                        self.reserved_cues = drive.cues
                        self.reserve_changed = True
                        self.available_cues = []
                    if decision.keep_trigger:
                        self.recalled.append(dict(frame=frame.seq, armed_entry=state['armed_entry']))
                    if decision.reuse_icons:
                        self.recalled.append(dict(frame=frame.seq, icons=len(drive.icon_watch.bindings)))
                    if decision.reuse_cues:
                        self.recalled.append(dict(frame=frame.seq, reactions=len(drive.cues)))
                    if self.attempt and decision.kind not in ('drive', 'recall'):
                        self.attempt.commit(decision, None, branch)
                    if decision.kind == 'maintain':
                        self._trace_decision(frame, engine, images, decision, drive, state,
                                             policy=None, disposition='maintain')
                        engine.scheduler.visual.clear_review(invalidated)
                        self._active_review = None
                        continue
                    if decision.recall:
                        self.recalled.append(dict(frame=frame.seq, slot=decision.recall.slot,
                                                  phase=decision.recall.phase, adapted=bool(decision.recall.action)))
                    if decision.kind not in ('drive', 'recall'):
                        self._trace_decision(frame, engine, images, decision, drive, state,
                                             policy=None, disposition='terminal')
                        self.debrief_requested = decision.kind == 'debrief'
                        if decision.kind == 'done':
                            self.goal_claim = dict(
                                frame=frame.seq,
                                at_ms=round((frame.captured - engine.origin) * 1000),
                                summary=decision.summary,
                            )
                        self.status = {'done': 'completed', 'debrief': 'blocked'}.get(decision.kind, decision.kind)
                        self.summary = decision.summary
                        return
                if self.calls >= self.budget:
                    if decision is not None:
                        self._trace_decision(frame, engine, images, decision, drive, state,
                                             policy=None, disposition='budget_exhausted')
                    break
                generation += 1
                prior_watch = drive.icon_watch
                if drive.on_gauge:
                    self.proposed[generation] = drive
                self.policy_ready_ms.append(round((perf_counter() - frame.captured)*1000))
                engine.scheduler.take_over_frame = (state.get('active_reaction', {}).get('frame')
                                                    if decision and decision.take_over else None)
                if self.attempt:
                    self.attempt.commit(decision, generation, branch, cues=drive.cues,
                                        measuring=measuring, drive=drive)
                # The observed target owns just this chunk, including a recalled loop.
                engine.scheduler.measured_chunk = (generation if measuring and drive.chunk and decision
                                                    and not decision.independent_chunk else None)
                published_combat = bool(
                    combat_plan
                    or (self.attempt and self.attempt.episode and self.attempt.episode.short.combat_active)
                )
                published_obs_dependent = bool(
                    published_combat
                    or (captured_in_combat and not drive.travel)
                )
                engine.scheduler.pending = generation, drive
                if inspection:
                    self.trace.append(f'frame {frame.seq} repeated obstruction: inspect on next stop yaw={inspection}')
                engine.scheduler.pending_source = (frame.seq, published_combat)
                engine.scheduler.pending_observed_ms = round((frame.captured - engine.origin) * 1000)
                engine.scheduler.pending_obs_dependency = (
                    (generation, frame.seq) if published_obs_dependent else None
                )
                detector.publish(generation, patch)
                if choice and not published_combat:
                    self.observations.exploration.publish(generation, choice)
                    self.trace.append(f'frame {frame.seq} junction {choice.junction.frame} '
                                      f'selected exit {choice.index} from current view')
                if decision is not None:
                    self._trace_decision(frame, engine, images, decision, drive, state,
                                         policy=generation, disposition='queued_pending')
                engine.scheduler.visual.clear_review(invalidated)
                self._active_review = None
                engine.condition.notify_all()
            if self.hud and decision is not None:
                self.hud.update_status(decision.summary[:40], step=f'实时 {self.calls}')
        raise_if_cancel_requested(engine.cancel)
        self.status, self.summary = 'max_steps', 'Review budget exhausted. Controls released.'

    def _worker(self, engine, detector):
        try:
            self._review(engine, detector)
        except CancellationRequested:
            if not engine.cancel.is_set():
                raise
        except Exception as exc:
            self.failure = exc
            engine.token.trigger('review_failed')
        else:
            engine.token.trigger('review_complete')

    def execute(self, backend, window, observation, monitor, cancel):
        from ..realtime.drive_vision import DriveDetector

        scope = self.view.scope
        detector = DriveDetector(observation, scope)
        if (scope.tracker.stuck_detection and scope.tracker.backend != 'correlation'
                and 'move_relative' in scope.controls and len(scope.controls) > 1):
            self.terrain = TerrainGuide.installed()
        if self.attempt and self.attempt.strategy.counts_per_revolution:
            detector.panorama.estimate = self.attempt.strategy.counts_per_revolution
        ledger = self.advisor.progress if self.advisor else None
        if ledger:
            ledger.routes = self.routes
        device = backend.reflex_device(window, observation)
        device.limit_pointer(scope.area)
        def on_foreground_wait(waiting: bool) -> None:
            activity = getattr(getattr(self.advisor, 'director', None), 'activity', None)
            if activity:
                activity.phase('paused' if waiting else 'running')
                activity.mark('actor', 'waiting', 'released' if waiting else 'resuming')
            if waiting:
                report_tool_progress(dict(state='await_foreground', controls_released=True), request_report=True)
                if self.hud:
                    self.hud.update_status('已切出窗口，等待切回继续', step='等待前台')
            else:
                report_tool_progress(dict(state='controlling', steerable=True), request_report=True)
                if self.hud:
                    self.hud.update_status('已切回游戏，继续运行', step=f'实时 {self.calls}')

        engine = ReflexEngine(
            float('inf'), Tuning(threshold=scope.threshold), cancel, frame_age_limit=LIVE_FRAME_GAP_TOLERANCE,
            probe_limit=.450, wait_on_focus_loss=True, on_foreground_wait=on_foreground_wait, pause_token=self.pause_token)
        stream = reflex.WgcStream(window, observation)
        stream.max_frame_age = LIVE_FRAME_GAP_TOLERANCE
        def retain_evidence(frame):
            session_ms = max(0, round((frame.captured - engine.origin) * 1000))
            self.last_evidence = self.view.live_evidence(frame, session_ms)

        if self.attempt:
            from .learning.cue_memory import entry_choices
            self.attempt.bind(scope)
            self.records = entry_choices(self.attempt.strategy.entry_examples, scope, self.records)
            archive_path = getattr(getattr(self.attempt, 'archive', None), 'path', None)
            trace_enabled = bool(getattr(getattr(self.attempt, 'options', None), 'trace_frames', False))
            if archive_path is not None and not trace_enabled:
                run_root = archive_path.parent.parent / 'runs' / archive_path.stem
                self.recorder = LiveFrameRecorder(run_root, label=f'r{self.attempt.strategy.number + 1}')
        episode = self.attempt.episode if self.attempt else None
        workers = [('game-review', lambda: self._worker(engine, detector))]
        if self.terrain:
            self.route_watch = RouteWatch(self.terrain.models)
            workers.append(('route-watch', lambda: self.route_watch.run(engine, detector)))
        dedicated_terminal = bool(episode and episode.terminal_screens.has_references)
        if episode:
            episode._terminal_watcher_dedicated = dedicated_terminal
            workers.append(('temporal-perception', lambda: episode.observe(engine, detector)))
            if dedicated_terminal:
                workers.append(('terminal-watch', lambda: episode.observe_terminal_screens(engine, detector)))
        initial_cph = float(self.attempt.strategy.counts_per_half) if self.attempt and self.attempt.strategy.counts_per_half else None
        failed = True
        try:
            if self.attempt:
                from .learning.frame_trace import attach_episode_trace
                attach_episode_trace(self.attempt, scope)
            receipt = engine.execute(window, monitor, device, stream, detector, None,
                lambda inputs, origin: DriveScheduler(device, inputs, origin, scope, detector=detector,
                    on_depletion=ledger.record_depletion if ledger else None, short=episode.short if episode else None,
                    initial_counts_per_half=initial_cph),
                workers=workers, finish_on_cap=True, on_final_frame=retain_evidence)
            failed = False
        finally:
            if episode:
                episode._terminal_watcher_dedicated = False
                try:
                    if episode.tactics:
                        episode.timing_choices = episode.tactics.close()
                    episode.damage.finish()
                    if episode.tutor and episode.frames:
                        episode.tutor.tick(episode, engine.origin, final=True)
                    wait_shadow = (
                        not failed
                        and not cancel.is_set()
                        and not engine.errors
                        and not engine.remaining_workers
                    )
                    episode.finish_shadow(wait=wait_shadow, cancel=cancel)
                finally:
                    if not episode.shadow.closed:
                        episode.finish_shadow(wait=False)
                    episode.close_trace(reason='exception' if failed else (engine.token.reason or 'normal'))
            if engine.scheduler:
                stats = engine.scheduler.stats()
                stats['expired_plans'] = self.expired_plans
                if self.terrain:
                    stats['terrain'] = self.terrain.stats()
                    stats['route_watch'] = self.route_watch.stats()
                self.completed = stats['policies']
                feedback = engine.feedback.stats()
                self.metrics = dict(stats, reason=engine.token.reason, review_ms=self.inference_ms,
                                    recalled=self.recalled, map_observations=self.map_observations,
                                    recent_inputs=list(self.observations.attempts),
                                    capture_intervals_ms=self.observations.capture_intervals_ms, policy_ready_ms=self.policy_ready_ms,
                                    journal_wait_ms=self.observations.journal_wait_ms,
                                    expired_evaluations=engine.expired_evaluations, probe_skips=engine.probe_skips,
                                    engine_diagnostics=engine.diagnostics(), evaluated=feedback['evaluated'], evaluated_fps=feedback['evaluated_fps'],
                                    **stream.stats())
                if episode:
                    self.metrics.update(perception=episode.stats(), debrief_requested=self.debrief_requested)
                    if self.goal_claim is not None:
                        self.metrics['goal_claim'] = dict(self.goal_claim)
        if (self.attempt and engine.errors and len(engine.errors) == 1
                and not engine.remaining_workers and not engine.scheduler.held
                and engine.control_surface_error in ('native_focus', 'focus_changed')):
            # Only the native device can confirm a foreground transition. Any other control
            # surface failure is terminal, including a still-focused text surface.
            device.check()
        if engine.remaining_workers or engine.errors or engine.scheduler.held:
            raise ComputerUseError(f'Live session failed: {engine.remaining_workers + engine.errors}')
        raise_if_cancel_requested(cancel)
        if self.failure:
            if isinstance(self.failure, ComputerUseError):
                self.status, self.summary = 'blocked', str(self.failure)
            else:
                self.status, self.summary = 'error', f'Visual review failed ({transport_label(self.failure)}).'
        elif engine.token.reason != 'review_complete':
            self.status, self.summary = 'blocked', f'Continuous control stopped ({engine.token.reason}).'
        return dict(receipt, input_dispatched=any(e['source']=='agent' for e in receipt['input_events']),
                    completed_steps=self.completed, total_steps=self.completed, reflex=self.metrics)
