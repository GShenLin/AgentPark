"""One gameplay session. Remote decisions publish policies, never input events."""
from __future__ import annotations

import json
from time import perf_counter

from pydantic import ValidationError

from src.providers.provider_errors import ProviderTransportError
from src.runtime_cancellation import CancellationRequested, combine_cancel_sources, raise_if_cancel_requested
from src.tool_contracts import report_tool_progress
from ..contracts import ComputerUseError
from ..realtime.drive import Drive, DriveScheduler, LIVE_FRAME_GAP_TOLERANCE
from ..realtime.engine import ReflexEngine
from ..realtime.icon_watch import IconCatalog
from ..realtime.policy import Tuning
from . import reflex
from .live_prompt import runtime_prompt
from .live import Decision, LiveDecisionError
from .live_diagnostics import LiveFrameRecorder
from .live_observation import ObservationHistory, entry_context
from .route_memory import RouteView
from .spatial import MapMemory
from .vision_response import VisualResponseError, VisualStreamError, can_review_new_frame, transport_label


class LivePlan:
    def __init__(self, view, client, goal, steering, budget, trace, hud, *, pause_token=None):
        self.view, self.client, self.budget = view, client, budget
        self.trace, self.hud = trace, hud
        self.pause_token = pause_token
        self.advisor = self.attempt = None
        self.debrief_requested = False
        self.goal, self.steering = goal, steering
        self.advice_scope = (object(),)
        self.prompt = (f'Goal: {goal}\nUser steering: {steering}\n'
                       f'Authorized: {view.scope.controls}. Stay inside the authorized game window.')
        self.completed = self.calls = 0
        self.metrics = self.failure = self.last_evidence = None
        self.status, self.summary = 'blocked', 'Continuous control stopped before visual confirmation.'
        self.inference_ms = []
        self.observations = ObservationHistory(view)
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

    def _review(self, engine, detector):
        generation = previous = 0
        retrying = False
        schema_retries = 0
        schema_hint = ''
        prior_watch = None
        while self.calls < self.budget:
            if self.pause_token is not None:
                self.pause_token.wait_if_paused(engine.cancel)
            frame, invalidated, state, motion = self.observations.next_frame(engine, previous)
            previous = frame.seq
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
                                               controls=controls, motion=sample, attempts=list(self.observations.attempts)[-5:],
                                               player_assisted=state.get('player_assisted', False),
                                               player_actions=state.get('player_actions'),
                                               measuring=measuring, location=location, sensors={k: state[k] for k in (
                                                   'recent_reactions', 'active_reaction', 'chunk_waits', 'lowest_verified_fill',
                                                   'bar_levels', 'cue_diagnostics', 'resource_states', 'withheld_states', 'feature_motion', 'cue_sources', 'without_drop', 'remaining_index',
                                                   'gauge_region', 'anchored_fill', 'additional_gauges', 'recent_icons',
                                                   'previous_gauge_loss', 'visual_events', 'priority_skips') if k in state})
            decision = drive = patch = branch = None
            learning = {}
            if self.attempt:
                extra, learning = self.attempt.prompt(frame, engine, self.advisor, images[-1], location=location,
                                                      player_assisted=state.get('player_assisted', False),
                                                      player_actions=state.get('player_actions'),
                                                      actor_actions=state.get('actor_actions'),
                                                      withheld=state.get('withheld'))
                prompt += extra
            prompt = runtime_prompt(prompt, traversal=state.get('stillness_detection') and not measuring,
                                    schema_hint=schema_hint, schema_retries=schema_retries)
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
                        drive, branch = self.attempt.resolve(decision, drive, self.view.scope, self.advisor, self.advice_scope)
                    elif (decision.kind == 'debrief' or decision.lesson or decision.used_advice
                          or decision.guard or decision.move_counters or decision.adopt_counters
                          or decision.trial or decision.intercept or decision.on_loss or decision.arm_now
                          or decision.if_obstructed or decision.study_controls):
                        raise LiveDecisionError('No learning attempt is active.')
                    if drive and drive.on_no_depletion and not drive.on_gauge and not measuring:
                        raise LiveDecisionError('An existing measured goal or on_gauge.depletion_step is required.')
            except CancellationRequested:
                if not invalidated.is_set():
                    raise
            except (ValidationError, LiveDecisionError, VisualResponseError) as exc:
                if invalidated.is_set():
                    continue
                if self.calls >= self.budget:
                    break
                if schema_retries >= 5:
                    raise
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
                if retrying or not can_review_new_frame(exc) or self.calls >= self.budget:
                    raise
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
                patch = detector.prepare(frame, drive, catalog=catalog)
            if decision and decision.map_view and not invalidated.is_set() and not engine.cancel.is_set():
                event = self.maps.observe(decision.map_view, images[-1][2])
                self.map_observations.append(dict(event, frame=frame.seq))
            with engine.condition:
                if engine.cancel.is_set():
                    return
                if engine.awaiting_foreground:
                    self.trace.append(f'frame {frame.seq} paused: awaiting foreground window')
                    continue
                if invalidated.is_set():
                    engine.scheduler.reviews_discarded += 1
                    self.trace.append(f'frame {frame.seq} superseded by {engine.scheduler.visual.superseded_by}')
                    continue
                if drive and decision:
                    cause = engine.scheduler.visual.expired(frame.seq, measuring=measuring,
                                                            tracking=drive.view == 'track')
                    if cause:
                        engine.scheduler.reviews_discarded += 1
                        age = round((perf_counter()-frame.captured)*1000)
                        self.expired_plans.append(dict(frame=frame.seq, age_ms=age, reason=cause,
                                                       latest_frame=engine.latest_frame.seq))
                        self.trace.append(f'frame {frame.seq} proposal expired: {cause}, reobserve now')
                        continue
                if decision is not None:
                    self.trace.append(f'frame {frame.seq} {decision.kind}: {decision.summary}')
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
                        continue
                    if decision.recall:
                        self.recalled.append(dict(frame=frame.seq, slot=decision.recall.slot,
                                                  phase=decision.recall.phase, adapted=bool(decision.recall.action)))
                    if decision.kind not in ('drive', 'recall'):
                        self.debrief_requested = decision.kind == 'debrief'
                        self.status = {'done': 'completed', 'debrief': 'blocked'}.get(decision.kind, decision.kind)
                        self.summary = decision.summary
                        return
                if self.calls >= self.budget:
                    break
                generation += 1
                prior_watch = drive.icon_watch
                if drive.on_gauge:
                    self.proposed[generation] = drive
                self.policy_ready_ms.append(round((perf_counter() - frame.captured)*1000))
                engine.scheduler.take_over_frame = (state.get('active_reaction', {}).get('frame')
                                                    if decision and decision.take_over else None)
                if self.attempt:
                    self.attempt.commit(decision, generation, branch, cues=drive.cues, measuring=measuring)
                # The observed target owns just this chunk, including a recalled loop.
                engine.scheduler.measured_chunk = (generation if measuring and drive.chunk and decision
                                                    and not decision.independent_chunk else None)
                engine.scheduler.pending = generation, drive
                detector.publish(generation, patch)
                engine.condition.notify_all()
            if self.hud and decision is not None:
                self.hud.update_status(decision.summary[:40], step=f'实时 {self.calls}')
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
        if self.attempt and self.attempt.strategy.counts_per_revolution:
            detector.panorama.estimate = self.attempt.strategy.counts_per_revolution
        ledger = self.advisor.progress if self.advisor else None
        if ledger:
            ledger.routes = self.routes
        device = backend.reflex_device(window, observation)
        device.limit_pointer(scope.area)
        def on_foreground_wait(waiting: bool) -> None:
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
            self.last_evidence = self.view.live_evidence(frame, round((perf_counter()-frame.captured)*1000))

        if self.attempt:
            from .learning.cue_memory import entry_choices
            self.attempt.bind(scope)
            self.records = entry_choices(self.attempt.strategy.entry_examples, scope, self.records)
            archive = getattr(self.attempt, 'archive', None)
            archive_path = getattr(archive, 'path', None)
            if archive_path is not None:
                run_root = archive_path.parent.parent / 'runs' / archive_path.stem
                self.recorder = LiveFrameRecorder(run_root, label=f'r{self.attempt.strategy.number + 1}')
        episode = self.attempt.episode if self.attempt else None
        workers = [('game-review', lambda: self._worker(engine, detector))]
        if episode:
            workers.append(('temporal-perception', lambda: episode.observe(engine, detector)))
        initial_cph = (float(self.attempt.strategy.counts_per_half)
                       if self.attempt and self.attempt.strategy.counts_per_half else None)
        try:
            receipt = engine.execute(window, monitor, device, stream, detector,
                None,
                lambda inputs, origin: DriveScheduler(device, inputs, origin, scope, detector=detector,
                    on_depletion=ledger.record_depletion if ledger else None, short=episode.short if episode else None,
                    initial_counts_per_half=initial_cph),
                workers=workers, finish_on_cap=True,
                on_final_frame=retain_evidence)
        finally:
            if episode:
                if episode.tactics:
                    episode.timing_choices = episode.tactics.close()
                episode.damage.finish()
                if episode.tutor and episode.frames:
                    episode.tutor.tick(episode, engine.origin, final=True)
            if engine.scheduler:
                stats = engine.scheduler.stats()
                stats['expired_plans'] = self.expired_plans
                self.completed = stats['policies']
                feedback = engine.feedback.stats()
                self.metrics = dict(stats, reason=engine.token.reason, review_ms=self.inference_ms,
                                    recalled=self.recalled, map_observations=self.map_observations,
                                    recent_inputs=list(self.observations.attempts),
                                    capture_intervals_ms=self.observations.capture_intervals_ms, policy_ready_ms=self.policy_ready_ms,
                                    journal_wait_ms=self.observations.journal_wait_ms,
                                    expired_evaluations=engine.expired_evaluations, probe_skips=engine.probe_skips,
                                    evaluated=feedback['evaluated'], evaluated_fps=feedback['evaluated_fps'],
                                    **stream.stats())
                if episode:
                    self.metrics.update(perception=episode.stats(), debrief_requested=self.debrief_requested)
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
