"""Bounded attempts under one task. No input lease or control is retained for retrospective analysis."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
from time import perf_counter, sleep

from pydantic import ValidationError

from src.runtime_cancellation import CancellationRequested
from src.tool_contracts import report_tool_progress
from ...contracts import ComputerUseError
from ..live_memory import Scene
from ..turn_control import RunCancellation
from ..vision_response import transport_label
from .archive import Archive
from .attempt import Attempt
from .contracts import LearningOptions
from .cue_memory import remember_cues
from .guide_catalog import GuideCatalog
from .incident_review import IncidentLearner
from .navigation import Navigator
from .map_store import MapStore
from .mission_evidence import MissionEvidence
from .receipt import local_timing, short_advice
from .tutor import Tutor
from .tactics import TacticalActor


class Campaign:
    def __init__(self, options: LearningOptions, config, run, cancel, actor, gameplay, owner, profile=None):
        self.options, self.config, self.run = options, config, run
        self.start = perf_counter()
        self.cancel = RunCancellation(cancel, run.token)
        self.owner, self.service, self.memory = owner, actor.service, actor.live_memory
        self.guard = actor.human_guard
        target, ref = self.service.actor_reference(owner, gameplay.model_dump(), self.cancel)
        self.target, self.rect = target, ref.rect
        self.scene = Scene.from_scope(owner, ref.window, gameplay)
        if options.resource:
            options.resource.check((gameplay.area.width, gameplay.area.height))
        self.bindings = self.memory.bindings(target, profile)
        self.revision, self.strategy = self.memory.acquire_strategy(self.scene, options)
        self.archive = Archive(profile, self.bindings.application)
        self.archive.restore(self.strategy)
        self.map_path = profile.parent/'maps'/(self.bindings.application+'.json') if profile else None
        maps = MapStore.load(self.map_path, self.memory.maps(self.scene)) if self.map_path else []
        self.loaded = dict(maps=maps, application=self.bindings.application, bindings=len(self.bindings.entries),
                           cue_examples=len(self.strategy.cue_examples),
                           entry_examples=len(self.strategy.entry_examples),
                           available=len(self.bindings.context(self.scene.controls)),
                           prerequisites=len(self.strategy.prerequisites),
                           prior_incidents=len(self.strategy.incidents),
                           move_catalog=self.strategy.detectors.motor.index(),
                           player_mechanics=self.strategy.curriculum.describe(),
                           prior_reviews=self.strategy.number, prior_impacts=len(self.archive.impacts), places=len(self.strategy.places),
                           routes=len(self.strategy.routes), trails=len(self.strategy.trails),
                           journeys=len(self.strategy.journeys), references=len(self.strategy.answers),
                           meter=self.strategy.meter is not None, rules=self.strategy.detectors.describe())
        self.guide = GuideCatalog(options.public_guide, options.public_questions) if options.public_guide else None
        self.teaching_cursor = 0
        self.rounds = []
        self.steps = self.calls = 0
        self.stop = None
        self.steering = run.steering.revision
        self.query = None

    def prepare(self, actor, reviewer, search, *, planner=None, timing_actor=None, external_search=False):
        planner = planner or reviewer
        self.cancel.check()
        allowed = self.config.max_steps
        actor.config = replace(self.config, max_steps=None if allowed is None else allowed-self.calls)
        self.run.advisor.bindings = self.bindings
        self.run.advisor.controls = self.scene.controls
        self.run.advisor.progress.include_landmarks(self.strategy.places)
        if self.strategy.routes:
            route_mem = self.memory.routes(self.scene)
            route_mem.import_records(self.strategy.routes)
            self.run.advisor.progress.include_landmarks(route_mem.known_places())
        if self.strategy.plan:
            self.run.advisor.current_stage = self.strategy.plan.next_stage.model_dump()
        elif self.strategy.lessons:
            self.run.advisor.current_stage = self.strategy.lessons[-1].debrief.plan.model_dump()
        actor.attempt = Attempt(self.options, self.strategy, self.bindings, archive=self.archive)
        if timing_actor:
            actor.attempt.tactics = TacticalActor(timing_actor, self.run.goal, self.run.advisor, self.bindings)
        actor.attempt.evidence = self.run.advisor.mission_evidence = MissionEvidence(self.strategy.tracked, self.strategy.markers)
        actor.attempt.analyst = IncidentLearner(reviewer, self.cancel, self.run.goal)
        actor.attempt.tutor = Tutor(self.run.teaching, reviewer, self.cancel, self.run.goal,
                                    self.strategy.curriculum, self.teaching_cursor,
                                    preplay=self.options.teachings, inspect_brief=not self.rounds)
        self.lookups = []
        guide = self.guide if self.options.public_guide and not external_search else None

        def research(query):
            if guide:
                guide.reserve(query, self.strategy.answers)
            elif query not in self.options.public_questions or query in self.strategy.answers:
                raise ValueError('A guide request must select an authorized unanswered question.')
            self.run.advisor.start_research(partial(search, query=query), cancel=self.cancel)
            self.query = query

        def refresh_questions():
            if self.query:
                answer = self.run.advisor.take_research()
                if answer is None:
                    return {}
                self._store_answer(answer)
            guide.refresh(planner, self.strategy.answers, self.cancel)
            return guide.choices(self.strategy.answers)

        available = () if external_search or self.query else self.options.public_questions
        actor.attempt.navigator = Navigator(planner, self.cancel, self.run.goal, self.strategy,
                                            questions=available, research=research,
                                            refresh_questions=refresh_questions if guide else None)
        if self.query:
            research(self.query)

    def _store_answer(self, answer):
        record = dict(answer, query=self.query)
        if self.options.public_guide and self.query in self.guide.entries:
            record['indexed_from'] = self.guide.entries[self.query]
        self.lookups.append(record)
        if answer['status'] == 'completed':
            self.strategy.answers[self.query] = answer
        self.query = None

    def _can_review(self, actor, result, metadata, *, review_cancel=None):
        if self.cancel.is_set():
            return self.run.token.reason or 'cancelled'
        if review_cancel is not None and review_cancel.is_set():
            return 'review_cancelled_or_expired'
        if self.run.steering.revision != self.steering:
            return 'steered'
        if result.status in ('error', 'interrupted_by_user', 'needs_confirmation'):
            return result.status
        if metadata.get('error'):
            return 'advisor_error'
        if actor.attempt.episode is None or not actor.attempt.episode.frames:
            return 'no_verified_frames'
        if result.status == 'stopped' and result.interrupt_reason != 'round_deadline':
            return 'stopped'
        return None

    def _can_continue(self, result, review):
        if review['status'] != 'reviewed':
            return review['status']
        if result.status == 'completed':
            return 'goal_reported'
        if result.status == 'blocked':
            latest = result.turn_timings[-1].reflex if result.turn_timings else None
            if not latest or not latest.get('debrief_requested'):
                return 'blocked'
        if self.run.steering.revision != self.steering:
            return 'steered'
        if self.cancel.is_set():
            return self.run.token.reason or 'cancelled'
        if self.config.max_steps is not None and self.calls >= self.config.max_steps:
            return 'decision_budget'
        if len(self.rounds) >= self.options.rounds:
            return 'round_budget'
        debrief = review['debrief']
        if review['renewal']['basis'] in ('stop', 'unchanged'):
            return 'no_new_experiment'
        if not debrief['resume'] or not debrief['change'].strip():
            return 'no_new_experiment'
        if any(r.get('review', {}).get('debrief', {}).get('change') == debrief['change'] for r in self.rounds[:-1]):
            return 'repeated_experiment'
        if any(r.get('review', {}).get('source') == review['source'] for r in self.rounds[:-1]):
            return 'duplicate_evidence'
        if len(self.rounds) >= 2 and all(r['status'] == 'stalled' for r in self.rounds[-2:]):
            renewal = review['renewal']
            if (renewal['basis'] not in ('new_branch', 'new_tactic', 'new_evidence')
                    or not renewal['difference'].strip()
                    or renewal['replaces'] != review['id'] - 1):
                return 'repeated_stall'
        return None

    def complete(self, actor, result, metadata, review_client):
        metadata['planning'] = actor.attempt.navigator.close()
        fg_switch = (result.status == 'stopped'
                     and result.interrupt_reason == 'foreground_changed' and not self.cancel.is_set())
        metadata['incidents'] = actor.attempt.analyst.close(grace_sec=15.0 if fg_switch else 0.0)
        self.steps += result.steps_executed
        self.calls += result.llm_turns
        row = dict(round=len(self.rounds)+1, status=result.status, summary=result.summary,
                   elapsed_ms=result.elapsed_ms, decisions=result.llm_turns, steps=result.steps_executed,
                   advisory={k: metadata[k] for k in ('requests', 'completed', 'delivered', 'graph_guidance_hits', 'error') if k in metadata})
        row['navigation'] = dict(
            route_matches=len((metadata.get('progress') or {}).get('route_matches') or ()),
            graph_guidance_hits=int(metadata.get('graph_guidance_hits') or 0),
            trail_hits=len(getattr(actor.attempt, 'trail_hits', ())),
        )
        row['bindings'] = self.bindings.report(self.scene.controls, actor.attempt.binding_start)
        if result.turn_timings and result.turn_timings[-1].reflex:
            row['local_timing'] = local_timing(result.turn_timings[-1].reflex)
            choices = row['local_timing'].get('timing_choices', [])
            if choices:
                row['advisory'].update(short_advice(row['local_timing']))
            if actor.attempt.episode:
                remember_cues(self.strategy.cue_examples, actor.attempt.published_cues,
                              row['local_timing'].get('cue_events', []), actor.attempt.episode.size,
                              f'attempt-{self.strategy.number+1}',
                              diagnostics=row['local_timing'].get('cue_diagnostics', ()))
        exported_routes = self.memory.routes(self.scene).export_records(limit=48)
        trails_changed = False
        if actor.attempt.episode and actor.attempt.episode.trails.completed:
            from ..route_trail import TrailMemory
            tmem = TrailMemory(self.strategy.trails)
            for trail in actor.attempt.episode.trails.completed:
                tmem.add(trail)
            updated_trails = tmem.export_records(limit=6)
            if updated_trails != self.strategy.trails:
                self.strategy.trails = updated_trails
                trails_changed = True
        cpr_changed = False
        if result.turn_timings and result.turn_timings[-1].reflex:
            last_reflex = result.turn_timings[-1].reflex
            measured_cpr = last_reflex.get('counts_per_revolution')
            if isinstance(measured_cpr, int) and 200 <= measured_cpr <= 50000 and measured_cpr != self.strategy.counts_per_revolution:
                self.strategy.counts_per_revolution = measured_cpr
                cpr_changed = True
            measured_cph = last_reflex.get('counts_per_half')
            if isinstance(measured_cph, int) and 80 <= measured_cph <= 900 and measured_cph != self.strategy.counts_per_half:
                self.strategy.counts_per_half = measured_cph
                cpr_changed = True
        if exported_routes != self.strategy.routes or trails_changed or cpr_changed or self.strategy.default_guard is not None:
            self.strategy.routes = exported_routes
            self.memory.save_strategy(self.revision, self.strategy, archive=self.archive)
        if actor.attempt.tutor:
            tutor = actor.attempt.tutor
            tutor.finish(actor.attempt.episode)
            changed = tutor.curriculum != self.strategy.curriculum
            self.strategy.curriculum = tutor.curriculum
            if changed:
                self.memory.save_strategy(self.revision, self.strategy, archive=self.archive)
            self.teaching_cursor = tutor.cursor
            row['teaching'] = dict(events=tutor.events, rules=tutor.curriculum.describe(),
                                   pending_teachings=len(tutor.curriculum.pending_teachings),
                                   unread=len(self.run.teaching.since(tutor.cursor)))
        row['planning'] = metadata['planning']
        row['incidents'] = metadata['incidents']
        self.strategy.remember_incidents(row['incidents'])
        facts = actor.attempt.evidence.snapshot()
        self.strategy.tracked, self.strategy.markers = facts.target, facts.markers
        row['last_named_location'] = facts.marker_context()
        row['waypoint'] = facts.waypoint
        row['shared_approaches'] = facts.approaches
        row['recent_availability'] = facts.availability
        row['observed_path'] = facts.path
        row['tracked_objective'] = facts.target_context()
        if self.query:
            self._store_answer(metadata['research'])
        if self.options.public_guide:
            row['public_index'] = self.guide.finish_attempt()
            row['guide_lookups'] = self.lookups
        elif self.lookups:
            row['research'] = self.lookups[-1]
        row['input_deadline_reached'] = result.interrupt_reason == 'round_deadline'
        self.rounds.append(row)
        if self.map_path:
            MapStore.save(self.map_path, self.memory.maps(self.scene))
        if any(item['accepted'] for item in row['bindings']['updates']):
            self.bindings.save()
        if (result.status == 'stopped'
                and result.interrupt_reason == 'foreground_changed'):
            row['selections'] = actor.attempt.report(metadata) if actor.attempt.episode else []
            if self.cancel.is_set():
                self.stop = self.run.token.reason or 'cancelled'
            elif self.run.steering.revision != self.steering:
                self.stop = 'steered'
            elif self.config.max_steps is not None and self.calls >= self.config.max_steps:
                self.stop = 'decision_budget'
            elif len(self.rounds) >= self.options.rounds:
                self.stop = 'round_budget'
            elif metadata.get('error'):
                self.stop = 'advisor_error'
            # A lost foreground ends input. Completed in-play lessons remain valid even
            # when no additional round is available. Never start another review here.
            if not self.stop or self.stop == 'round_budget':
                if actor.attempt.episode:
                    actor.attempt.analyst.collect_after_play(actor.attempt.episode, self.strategy)
                actor.attempt.remember(metadata.get('progress', {}))
                self.memory.save_strategy(self.revision, self.strategy, archive=self.archive)
            row['transition'] = self.stop or 'await_foreground'
            return
        # This clock starts only after control has ended. It never limits live input.
        self.review_cancel = RunCancellation(self.cancel, self.run.token,
                                             perf_counter() + self.config.review_grace_sec)
        self.stop = self._can_review(actor, result, metadata, review_cancel=self.review_cancel)
        if self.stop:
            return
        actor.attempt.analyst.collect_after_play(actor.attempt.episode, self.strategy)
        actor.attempt.remember(metadata.get('progress', {}))
        # Keep verified progress even if model-based review fails or is cancelled.
        self.memory.save_strategy(self.revision, self.strategy, archive=self.archive)
        report_tool_progress(dict(state='reviewing', round=row['round'], status=result.status,
                                  controls_released=True), request_report=True)
        row['selections'] = actor.attempt.report(metadata)
        state = row['review_state'] = dict(status='analyzing', prior_reviews=self.strategy.number)
        try:
            # Retain the double-Esc stop throughout analysis, without holding a desktop lease.
            with actor.human_guard.session(self.review_cancel, token=self.run.token):
                client = review_client()
                try:
                    if actor.attempt.study.pages:
                        row['study'] = actor.attempt.study.read(client, self.bindings, self.review_cancel)
                        row['bindings'] = self.bindings.report(self.scene.controls, actor.attempt.binding_start)
                        self.bindings.save()
                    public = self.guide.choices(self.strategy.answers) if self.options.public_guide else None
                    report = self.strategy.learn(episode=actor.attempt.episode, result=result,
                        assistance=metadata, options=self.options, goal=self.run.goal, client=client,
                        cancel=self.review_cancel, guide_choices=public,
                        round_index=len(self.rounds), round_budget=self.options.rounds)
                    self._publish_review(row, state, report)
                finally:
                    client.close()
                self.stop = self._can_continue(result, row['review'])
                if not self.stop:
                    self.query = row['review'].get('research_request')
                row['transition'] = self.stop or 'continue'
                report_tool_progress(dict(state='mission_reviewed', round=row['round'],
                    status=result.status, transition=row['transition'],
                    renewal=row['review'].get('renewal')), request_report=True)
        except CancellationRequested:
            self.stop = self.run.token.reason or ('review_cancelled' if self.cancel.is_set()
                else 'review_expired' if self.review_cancel.expired else 'review_interrupted')
            state['interruption'] = self.stop
        except Exception as exc:
            self.stop = 'review_failed'
            if isinstance(exc, ValidationError) and exc.errors():
                e0 = exc.errors()[0]
                loc = '.'.join(str(x) for x in e0.get('loc', ()))
                row['error'] = f"{loc}: {e0['msg']}" if loc else e0['msg']
            else:
                row['error'] = str(exc)[:180] if isinstance(exc, ValueError) else transport_label(exc)

    def _publish_review(self, row, state, report):
        """An analysis is a lesson only after the same revision has committed."""
        state['status'] = 'generated'
        row['uncommitted_review'] = report
        self.review_cancel.check()
        self.memory.save_strategy(self.revision, self.strategy, archive=self.archive)
        row['review'] = row.pop('uncommitted_review')
        state.update(status='committed' if report['status'] == 'reviewed' else report['status'],
                     durable=self.archive.path is not None, latest=self.strategy.number)

    def _wait_for_target(self):
        """The input lease has ended. Never activate a window or sample another application."""
        with self.guard.session(self.cancel, token=self.run.token):
            began = perf_counter()
            announced = False
            while True:
                self.cancel.check()
                if self.run.steering.revision != self.steering:
                    self.stop = 'steered'
                    return
                with self.service.access(self.cancel):
                    window = self.service.backend.resolve(self.target)
                if window['is_foreground']:
                    self.rounds[-1]['foreground_wait_ms'] = round((perf_counter()-began)*1000)
                    return
                if not announced:
                    report_tool_progress(dict(state='await_foreground', controls_released=True),
                                         request_report=True)
                    announced = True
                sleep(.25)

    def refresh(self, gameplay):
        """Only a fresh foreground reference to the same window lifetime and viewport can resume."""
        try:
            self.cancel.check()
            self._wait_for_target()
            if self.stop:
                return None
            state = self.service.call('get_window_state', self.owner, dict(
                window=self.target, include_screenshot=True, capture_mode='window', include_related=False,
                settle_mode='none', settle_ms=0, image_profile='fast'), self.cancel)
            renewed = gameplay.model_copy(update=dict(observation_id=state['observation_id']))
            _, ref = self.service.actor_reference(self.owner, renewed.model_dump(), self.cancel)
            if ref.rect != self.rect or Scene.from_scope(self.owner, ref.window, renewed) != self.scene:
                self.stop = 'scene_changed'
                return None
            if self.run.steering.revision != self.steering:
                self.stop = 'steered'
                return None
            return renewed
        except CancellationRequested:
            self.stop = self.run.token.reason or 'cancelled'
        except ComputerUseError as exc:
            self.stop = 'foreground_verification_failed'
            self.rounds[-1]['error'] = str(exc)
        return None

    def payload(self):
        rounds = self.rounds.copy()
        if rounds and self.stop:
            rounds[-1] = dict(rounds[-1], transition=self.stop)
        return dict(loaded=self.loaded, rounds=rounds, stop=self.stop,
                    elapsed_ms=round((perf_counter()-self.start)*1000), steps=self.steps, decisions=self.calls)
