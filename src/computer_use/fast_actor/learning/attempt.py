"""Join current visual evidence, actor choices, actual dispatch and subsequent independent reviews."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
import json
from time import perf_counter

from .cue_memory import standby_cues_from_examples
from .effect_evidence import isolated_effects, resource_instructions
from .opener_audit import audit_opening_skills
from .reflex_feedback import (
    apply_armed_hooks,
    collect_pending_counters,
    format_reflex_diagnostics_prompt,
    register_hook_proposals,
)
from .review import input_windows
from ..route_memory import view_signature
from ..route_trail import TrailMemory
from ...realtime.combat_observation import explicit_combat_intent
from ...realtime.directions import Directions
from ...realtime.drive_contracts import Drive
from ..advice_contracts import AdviceReceipt
from ..live import LiveDecisionError
from .contracts import LearningOptions
from .recording import Episode
from .strategy import Strategy
from .study import PageStudy


@dataclass(frozen=True)
class Review:
    frame: int
    captured: float
    receipt: AdviceReceipt
    player_assisted: bool
    player_actions: dict | None = None
    actor_actions: dict | None = None
    withheld: dict | None = None


class Attempt:
    """One live run. Strategy has read access to the finished episode only."""

    def __init__(self, options: LearningOptions, strategy: Strategy, bindings, *, archive=None):
        self.archive = archive
        self.bindings = bindings
        self.binding_start = len(bindings.updates)
        self.options, self.strategy = options, strategy
        self.episode: Episode | None = None
        self.selections: list[dict] = []
        self.lesson = strategy.number
        self.background = strategy.visual_prompt(options.public_questions)
        self.replanned = strategy.visual_prompt(options.public_questions, replanned=True)
        self.instructions = ('\nThe human player may help. When player_assisted is true, reorient from the '
                             'fresh view. player_actions (physical) and actor_actions (your dispatched controls) '
                             'share one session clock in ms. Withheld entries never issued a press. '
                             'policy_activation separates player actions during decision latency from '
                             'the later response. Check whether the player already resolved a prompt. '
                             'Transferred holds stay with the player. Distinguish current held state from '
                             'events captured by the time of the picture. '
                             'Respect held actions, use demonstrated paths, and avoid repeating successful inputs. '
                             'Pointer motion gives timing only. An incomplete window cannot prove absence of input. '
                             'Continue autonomously toward the same goal. Mixed outcomes cannot '
                             'prove your own control effects. Respect the human movement in progress.')
        self.tutor = self.tactics = None
        self.current: Review | None = None
        self.study = PageStudy()
        self.reusable_intercept = None
        self.signals = {}
        self.pending_counters = {}
        self.directions = Directions()
        self.trail_memory = TrailMemory(getattr(strategy, 'trails', ()))
        self.trail_hits: list[dict] = []
        self.published_cues = {}
        self.navigator = self.course = self.evidence = self.analyst = None
        self.frames = deque(maxlen=26)
        self.preserved_through = 0
        self.last_view_ms = -1
        self.effects = []

    def bind(self, scope):
        self.episode = self.strategy.begin((scope.area.width, scope.area.height), scope.controls, self.options.resource)
        saved_guard = self.strategy.default_guard
        if saved_guard is not None:
            missing = saved_guard.controls.difference(scope.controls)
            if missing:
                self.instructions += (
                    f'\nSaved guard inactive for this run. Missing controls: {sorted(missing)}. '
                    'Choose a supported response using the current bindings.'
                )
            else:
                self.episode.short.standby_guard = saved_guard
        if self.archive:
            self.episode.damage.persist = self.archive.record_impacts
            refuted = frozenset(self.strategy.detectors.motor.refuted_impacts)
            active_impacts = tuple(
                s for s in self.archive.impacts
                if not (s.timing and s.timing.evidence.key in refuted)
            )
            self.episode.prior_impacts = active_impacts[-48:]
        self.episode.clock.refuted_impacts = frozenset(self.strategy.detectors.motor.refuted_impacts)
        self.controls = scope.controls
        self.instructions += resource_instructions(self.options)
        self.episode.tutor = self.tutor
        self.episode.tactics = self.tactics
        self.episode.monitor.install(self.strategy.curriculum.rules)
        self.signals = {i: example for i, example in enumerate(self.strategy.cue_examples, 1)
                        if example.available(self.episode.size, scope.controls)}
        self.episode.short.standby_cues = standby_cues_from_examples(
            self.strategy.cue_examples, self.episode.size, scope.controls,
        )
        has_chunk_controls = any(c != 'move_relative' for c in scope.controls)
        if self.signals and has_chunk_controls:
            choices = {}
            for i, item in self.signals.items():
                cue = item.cue
                edge = f'below<{cue.below}' if cue.below is not None else f'rise>{cue.rise}' if cue.rise is not None else f'fall>{cue.fall}'
                choices[i] = dict(
                    ctrl=cue.response().steps[0].control if cue.response().steps else cue.control,
                    hue=cue.hue, pat=cue.pattern, edge=edge,
                    box=[cue.region.x, cue.region.y, cue.region.width, cue.region.height],
                )
            self.instructions += (
                '\nArchived visual signals (verify scene/HUD, arm via top-level arm_now + reserve_cues=true before danger): '
                + json.dumps(choices, separators=(',', ':')))
        if has_chunk_controls:
            self.instructions += (
                '\nPlan for several seconds of model latency. Pick a useful continuous base action and local '
                'branches before entering danger. Use top-level intercept on approach and in close exchanges when '
                'motion toward a visible protected point warrants an immediate response. Set x,y,radius '
                'as viewport fractions. Local tracks are not identities. Pick your own finite response and '
                'optional after_clear for an opening. Re-arm on each replacement if relevant. '
                'Use preempt_movement to interrupt held travel and keys_ms to bound a measured approach. '
                'Inspect actual press delays and subsequent losses, not just selected branches.')
        else:
            self.instructions += (
                '\nPlan for several seconds of model latency. Pick a useful continuous base action '
                'before entering danger. Inspect actual press delays and subsequent losses.')
        if self.episode.resource:
            meter = json.dumps(self.episode.resource.name, ensure_ascii=False)
            on_loss_hint = (
                'When exposure is plausible, consider arming top-level on_loss with '
                'a finite response to a confirmed drop, even while exploring. It expires '
                'on replacement. '
                if has_chunk_controls else ''
            )
            self.instructions += (f'\nObserved resource {meter} is a visually calibrated hypothesis. '
                                  'Recheck against the image. A missing reading is unknown. '
                                  'Anticipate attacks from movement and commit a timely local response '
                                  f'when supported. {on_loss_hint}'
                                  'Choose actions independently from discovered bindings. '
                                  'When facing a repeated obstacle, consider unused learned '
                                  'abilities or a brief isolated experiment that will distinguish hypotheses.')

    def prompt(self, frame, engine, advisor, image, *, location=None, player_assisted=False, player_actions=None,
               actor_actions=None, withheld=None):
        self.current_image = image
        self.current = Review(frame.seq, frame.captured, advisor.receipt(), player_assisted, player_actions,
                              actor_actions, withheld)
        self.frames.append((self.current.receipt.decision, image[2]))
        if self.analyst:
            context = dict(tracked=self.evidence.snapshot().target_context(),
                           player_mechanics=self.tutor.curriculum.describe() if self.tutor else [])
            self.strategy.detectors = self.analyst.consult(self.episode, engine.condition,
                self.strategy.detectors, self.current.receipt.decision, context)
        with engine.condition:
            ready = tuple(self.episode.recent)
            now = round((frame.captured-engine.origin)*1000)
            losses = [[now-e.at_ms, e.before, e.after, e.decline_from] for e in self.episode.losses
                      if self.last_view_ms < e.confirmed_ms <= now]
            armed = self.episode.short.on_loss
            recent = [dict(event) for event in list(self.episode.short.history)[-2:]]
            motion = [dict(item) for item in list(self.episode.short.motion_stats)[-2:]]
            local = self.episode.short
            self.reusable_intercept = (local.motion.plan if local.motion and
                                       local.motion_epoch is engine.scheduler.control_epoch else None)
        self.last_view_ms = now
        self.directions = self.bindings.directions(self.controls)
        readings = [state for state in ready if 0 <= now-state.sample.ms <= 450]
        prompt = self.instructions
        clip = self.episode.clip(wait_shadow=False)
        effects = isolated_effects(clip, input_windows(clip), through=now, limit=5)
        self.effects = effects
        if effects:
            prompt += ('\nRecent isolated presses and delayed HUD changes. prior_idle_change is a comparable '
                       'preceding idle observation or null. Correlation only. Before repeating a one-time or '
                       'resource action check the current HUD and distinguish passive drift. '
                       + json.dumps(effects, separators=(',', ':')))
        if self.tutor:
            prompt += self.tutor.prompt(self.current.receipt.decision)
        studies = self.episode.damage.snapshot()
        if studies:
            prompt += ('\nIndependent local damage replay, hypotheses only. Compare visible attack phases '
                       'with actual inputs. Design one falsifiable defense timing experiment for the '
                       'next exposure and verify its feedback. Track IDs represent motion, not identity. '
                       + json.dumps([s.summary() for s in studies[-2:]], separators=(',', ':')))
        motor = self.strategy.detectors.motor
        in_combat = bool(
            (self.episode.latest and self.episode.latest.sample.level is not None)
            or studies or losses or armed is not None
        )
        pending_counters_preview = collect_pending_counters(
            motor, self.analyst.latest_counters if self.analyst else [], self.controls
        )
        has_chunk_controls = any(c != 'move_relative' for c in self.controls)
        if motor.moves:
            if in_combat or pending_counters_preview:
                prompt += ('\nLearned move phases with observed effect trials: '
                           + json.dumps(self.episode.retrieval.context(motor), ensure_ascii=False, separators=(',', ':')))
                if has_chunk_controls:
                    if self.tactics:
                        prompt += ('\nIn combat, design a top-level guard experiment when defense controls are known: choose the defense '
                                   'control, lead range, hold duration, interrupt setting and optional dodge fallback from '
                                   'observed attack timing and bar feedback. Your parallel short-horizon Actor also refines '
                                   'timing on live footage; omitting top-level guard and defer_guard on follow-up combat turns keeps '
                                   'the currently armed guard active while letting it refine. Outside combat, set top-level defer_guard=true. '
                                   'Require visible evidence before crediting defense. '
                                   + json.dumps(self.tactics.events[-2:], ensure_ascii=False, separators=(',', ':')))
                    else:
                        prompt += ('\nIn combat, design a top-level guard experiment when defense controls are known. '
                                   'Choose the defense control, lead range, hold duration, interrupt setting and optional '
                                   'dodge fallback from observed timing and bar feedback. Each distinct recognized attack '
                                   'can run another local trial without waiting for you. Unverified matches are experiments. '
                                   'Require visible evidence before crediting defense.')
            else:
                defer_note = '; set top-level defer_guard=true outside combat' if has_chunk_controls else ''
                prompt += (f'\nCombat move catalog ready ({len(motor.moves)} moves; full timing loads on combat contact'
                           f'{defer_note}).')
        if motion:
            prompt += '\nLocal interception coverage and motion onsets: ' + json.dumps(motion)
            if self.reusable_intercept and has_chunk_controls:
                prompt += ('\nUse top-level reuse_intercept=true if this plan still applies: '
                           + self.reusable_intercept.model_dump_json(exclude_defaults=True))
            if not self.episode.resource:
                prompt += '\nRecent responses: ' + json.dumps(recent)
        if self.strategy.detectors.candidates and in_combat:
            prompt += '\nCurrent detectors: ' + json.dumps(self.strategy.detectors.describe(),
                                                             ensure_ascii=False, separators=(',', ':'))
        if self.analyst and self.analyst.latest and in_combat:
            prompt += ('\nPrevious incident, not the current scene. Reassess relevance before using this '
                       'hypothesis. Verify any proposed change against a fresh observation. '
                       + json.dumps(self.analyst.latest, ensure_ascii=False, separators=(',', ':')))
        proposed_hooks = (
            register_hook_proposals(self.signals, self.analyst.latest_proposals, self.episode.size, self.controls)
            if self.analyst and self.analyst.latest_proposals else []
        )
        self.pending_counters = pending_counters_preview
        opener_audit = (
            (audit_opening_skills(clip, self.directions.keys) or list(getattr(self.strategy, 'last_opener_audit', ())))
            if in_combat else []
        )
        unwatched = {k: v for k, v in self.episode.prompts.unwatched.items() if k in self.controls}
        prompt += format_reflex_diagnostics_prompt(
            self.episode.latest_cue_diagnostics if in_combat else (),
            self.episode.recent_bursts if in_combat else (),
            proposed_hooks,
            unwatched_keycaps=unwatched or None,
            pending_counters=self.pending_counters or None,
            opener_audit=opener_audit or None,
        )
        if self.trail_memory.export_records() and image and image[2]:
            if not in_combat:
                import cv2, numpy as np
                arr = np.frombuffer(base64.b64decode(image[2]), np.uint8)
                decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if decoded is not None:
                    trail_hits = self.trail_memory.lookup(view_signature(decoded))
                    if trail_hits:
                        self.trail_hits.append(dict(decision=self.current.receipt.decision, hits=trail_hits))
                        prompt += (
                            '\nVisual breadcrumb trail match from prior traversal (untrusted visual similarity; '
                            'verify obstacles before moving; turn_to_align indicates camera turn to align with '
                            'the recorded path, remaining_hops counts waypoints left to destination): '
                            + json.dumps(trail_hits, ensure_ascii=False, separators=(',', ':'))
                        )
        if self.episode.resource:
            response = dict(new_drops=losses, recent_responses=recent,
                            currently_armed=armed.model_dump(exclude_defaults=True) if armed else None)
            on_loss_note = (
                'On replacement, omit on_loss unless explicitly needed (place top-level on_loss alongside drive, '
                'never inside drive). '
                if has_chunk_controls else ''
            )
            prompt += ('\nMeter feedback since prior decision [age_ms, before, after, decline_from]. '
                       'Non-null last field marks a gradual drain since that frame. Do not count each '
                       'threshold as a separate hit. '
                       f'A held input may not have prevented a drop. {on_loss_note}'
                       'Consider risk before starting any menu study. '
                       + json.dumps(response, separators=(',', ':')))
        if self.navigator:
            images = [(f'Current attempt review {i}', 'image/jpeg', data) for i, data in list(self.frames)[-2:]]
            facts = self.evidence.snapshot()
            self._remember_views(facts.traversals)
            if facts.shared_examples:
                prompt += ('\nVisible results during player assistance, player values [new presses,ms held]. '
                           'These examples suggest possibilities, not key meanings or action scripts. '
                           'Test an uncertain control separately when appropriate before relying on it. '
                           + json.dumps(facts.shared_examples[-2:], ensure_ascii=False, separators=(',', ':')))
            if facts.waypoint:
                waypoint = dict(facts.waypoint, readings=facts.waypoint['readings'][-4:],
                                current_icon_match=self.evidence.locate(image[2], self.current.receipt.decision))
                prompt += ('\nWaypoint sightings in prior views. The optional current icon match is visual '
                           'similarity only. Recheck current arrow and distance. A screen position gives no '
                           'world heading and a distance change alone cannot confirm progress. '
                           + json.dumps(waypoint, ensure_ascii=False, separators=(',', ':')))
            if facts.path and 'return_segment' in facts.path:
                prompt += ('\nRecent return to a known area [chronological observations]. Verify location. '
                           'Use the intervening places to identify the exit that led back. Check a different '
                           'branch if the goal is elsewhere. A repeated arrival does not prove a dead end. '
                           + json.dumps(facts.path['return_segment'], ensure_ascii=False, separators=(',', ':')))
            if facts.approaches:
                prompt += ('\nLast shared approach ending at a visibly confirmed crossing. Earlier player '
                           'presses may explain a later arrival. These observations do not establish causality. '
                           'Reorient from the current view before deciding. '
                           + json.dumps(facts.approaches[-1], ensure_ascii=False, separators=(',', ':')))
            if facts.availability:
                prompt += ('\nRecent UI status, local to the indicated view and place. A preview, offer or '
                           'selection does not show activation. Check for changes after any player or Actor input. '
                           + json.dumps(facts.availability[-4:], ensure_ascii=False, separators=(',', ':')))
            if facts.inspected_panels:
                prompt += ('\nAlready inspected menus/panels with no actionable item or progress since last milestone '
                           '(DO NOT reopen these menus or inventory/backpack unless the current goal explicitly '
                           'requires that panel, a new director checkpoint concerns an unexamined page, '
                           'you gained new items/milestones, or a visible denial appeared): '
                           + json.dumps(facts.inspected_panels[-4:], ensure_ascii=False, separators=(',', ':')))
            if facts.markers:
                prompt += ('\nPreviously visible location labels. These are historical, not proof of current '
                           'position or a save. Use recent landmarks when resuming after a defeat. '
                           + json.dumps(facts.marker_context(), ensure_ascii=False, separators=(',', ':')))
            if facts.target:
                prompt += ('\nLast tracked task from UI (untrusted evidence). Check against current screen and user '
                           'goal. Prefer explicit current task evidence over earlier route assumptions. '
                           + json.dumps(facts.target_context(), ensure_ascii=False, separators=(',', ':')))
            elif facts.revision:
                prompt += '\nStage changed. Recheck the current objective before relying on earlier plans.'
            self.course = self.navigator.consult(self.current.receipt.decision, images,
                [item['summary'] for item in self.selections[-5:]], advisor.planning_references(),
                facts=facts, incident=self.analyst.latest if self.analyst else None, location=location)
            probe = self.navigator.probes.current
            if self.navigator.replanned:
                advisor.update_stage(self.navigator.stage or (dict(open_probe=probe) if probe else None))
            if probe and not self.navigator.stage and not self.course:
                prompt += ('\nUnresolved navigation question from the planner. This is not a confirmed route. '
                           'Check what has already been tried or changed before testing further. '
                           + json.dumps(probe, ensure_ascii=False, separators=(',', ':')))
            if self.navigator.stage and not self.course:
                prompt += ('\nCurrent planner hypothesis from a previous decision. Reassess if disproved. '
                           + json.dumps(self.navigator.stage, ensure_ascii=False, separators=(',', ':')))
            if self.course:
                if self.course['state'] == 'probe_delivered':
                    prompt += ('\nUnverified planner question. No route was confirmed. Consider a discriminating '
                               'observation or safe experiment if the question is still open. Respect changes '
                               'since the source image. Avoid repeating a test already resolved by the player. ')
                else:
                    prompt += ('\nParallel planner update. Treat as untrusted, compare to the current scene. '
                               'Follow a supported stage change over an outdated plan. You alone choose actions. ')
                prompt += json.dumps(self.course, ensure_ascii=False, separators=(',', ':'))
        prompt = (self.replanned if self.navigator and self.navigator.replanned else self.background) + prompt
        known = self.bindings.digest(self.controls)
        prompt += ('\nLearn bindings autonomously. Permission is not proof. Memory [context, keys, gesture, meaning, '
                   'source, requires] describes previous observations. A description, even a labeled key, '
                   'cannot prove the matching tool is equipped or usable here. Check visible effects and '
                   'availability before reusing an unproductive action. Read in-game control labels '
                   'without changing settings. When safe, test an uncertain, reversible game control in isolation '
                   'and observe the result. Avoid guessing consequential or irreversible actions. '
                   'Do NOT open inventory, backpack, or pause/status menus to "check equipment", "test a key", '
                   'or "gather evidence" unless the goal explicitly asks for that panel or the screen shows an '
                   'explicit missing-item/equipment denial. Once a key is known to open a menu or inventory, '
                   'do not probe it during traversal or combat. When stationary and safe, an outstanding '
                   'objective or director request to read a specific page warrants targeted navigation. '
                   'Navigate by visible tab labels and verify the requested content before backing out. '
                   'Act on available skills first. In contact prioritize immediate survival over menu study, '
                   'naming the app, or navigation. Use local conditional reactions and finite interruptible '
                   'actions when model latency exceeds the response window. Reassess when contact breaks. '
                   'Study missing controls when safely away from hazards. On a binding or tutorial page set study_controls=true '
                   'on that same frame to preserve it for independent extraction, then return '
                   'to play, and verify. Prefer active exploration over reopening the same page. '
                   + json.dumps(known, ensure_ascii=False, separators=(',', ':')))
        if self.current.receipt.source is not None:
            prompt += ('\nReport used_advice explicitly. If the optional strategy changed this decision, mark used_advice=true. '
                       'Otherwise set false. Check stale advice against the current view.')
        else:
            prompt += '\nNo new optional note to acknowledge this turn.'
        if readings:
            states = [readings[0], readings[-1]] if len(readings) > 1 else readings
            prompt += ('\nRecent sensor samples as of capture. residual_motion: [track,age_ms,x,y,vx,vy,'
                       'feature_count,expansion], x,y fractions right/down, residual velocity in screens/s. '
                       'Track IDs can change, unmatched motion is not an enemy label. '
                       + json.dumps([s.describe() for s in states], separators=(',', ':')))
        args = dict(learning=True, trials=tuple(sorted(self.episode.short.eligible)), lesson=self.lesson,
                    directions=self.directions, advice=self.current.receipt.source is not None,
                    meter=self.episode.resource is not None)
        if self.reusable_intercept:
            args['reusable_intercept'] = True
        if self.signals:
            args['signals'] = tuple(self.signals)
        if self.pending_counters:
            args['counter_ids'] = tuple(sorted(self.pending_counters))
        if not (in_combat or self.pending_counters):
            args['in_combat'] = False
        return prompt, args

    def resolve(self, decision, drive, scope, advisor, advice_scope, *, local_obstruction=False):
        if decision.arm_now:
            if not set(decision.arm_now).issubset(self.signals):
                raise LiveDecisionError('Unavailable archived signal ID.')
            base_cues = list(drive.cues if decision.kind == 'recall' else decision.drive.cues)
            drive = apply_armed_hooks(self.signals, decision.arm_now, base_cues, drive, self.directions, scope)
        if decision.lesson is not None and decision.lesson != self.lesson:
            raise LiveDecisionError('Use the current lesson ID only.')
        receipt = self.current.receipt
        if decision.used_advice and receipt.source is None:
            raise LiveDecisionError('No new optional advice was delivered to this decision.')
        if decision.on_loss and (not self.episode.resource or
                                 not decision.on_loss.controls_used().issubset(scope.controls)):
            raise LiveDecisionError('on_loss requires a measured player meter and authorized controls.')
        if decision.guard and not decision.guard.controls.issubset(scope.controls):
            raise LiveDecisionError('Guard exceeds authorized controls.')
        if decision.adopt_counters and not set(decision.adopt_counters).issubset(self.pending_counters):
            raise LiveDecisionError('Unavailable proposed counter move_id.')
        if decision.move_counters:
            known_moves = {m.number for m in self.strategy.detectors.motor.moves}
            for prop in decision.move_counters:
                if prop.move_id not in known_moves:
                    raise LiveDecisionError(f'Unknown move_id {prop.move_id} for move_counter.')
                if prop.to_move_counter(scope.controls, authorized=True) is None:
                    raise LiveDecisionError('move_counter exceeds authorized controls or has overlapping beats.')
        if decision.guard and decision.guard.learned_state:
            rules = self.tutor.curriculum.rules if self.tutor else ()
            if not any(r.number == decision.guard.learned_state and r.intent == 'prefer' and r.verified
                       and r.control == decision.guard.control for r in rules):
                raise LiveDecisionError('Choose a verified prefer mechanic matching the guard control.')
        if decision.trial:
            decision.trial.authorize(scope.controls, self.episode.short.eligible)
        if decision.intercept and not decision.intercept.controls_used().issubset(scope.controls):
            raise LiveDecisionError('Intercept exceeds authorized controls.')
        branch = None
        if decision.if_obstructed:
            # Both branches must be authorized. A verdict can only select the alternative
            # specified by the actor for this very picture. Never wait for a late answer.
            drive.authorize(scope)
            alternate = Drive.model_validate({**drive.model_dump(), 'chunk': decision.if_obstructed},
                                             context={'directions': self.directions})
            alternate.authorize(scope)
            branch = (perf_counter()-self.current.captured <= 10
                      and (local_obstruction or advisor.obstruction_ready(receipt, advice_scope)))
            if branch:
                drive = alternate
        return drive, branch

    def commit(self, decision, generation: int | None, branch, *, cues=(), measuring=False, drive=None):
        receipt = self.current.receipt
        if generation is not None:
            if cues:
                self.published_cues[generation] = tuple(cues)
            short = self.episode.short
            short.directions = self.directions
            active_drive = drive if drive is not None else (decision.drive if decision else None)
            combat_intent = explicit_combat_intent(active_drive, decision=decision)
            in_traversal = bool(
                active_drive and active_drive.travel
                and not measuring and not combat_intent
            )
            combat_continuation = bool(
                not in_traversal
                and (short.guard is not None or short.combat_active)
            )
            carried_guard = None
            carried_standby = False
            allow_experiment = False
            combat_active = False
            if decision and decision.guard is not None:
                carried_guard = decision.guard
                allow_experiment = True
                combat_active = True
            elif decision and not decision.menu_control and not decision.defer_guard and not in_traversal:
                if measuring or combat_intent or combat_continuation:
                    carried_guard = short.guard or short.standby_guard
                    carried_standby = carried_guard is not None
                    allow_experiment = True
                    combat_active = True
            explicit_counters = bool(
                decision and (
                    any(mid in self.pending_counters for mid in decision.adopt_counters)
                    or any(prop.to_move_counter(self.controls, authorized=True) is not None
                           for prop in decision.move_counters)
                )
            )
            short.publish(generation, decision.trial if decision else None,
                          guard=carried_guard,
                          allow_experiment=allow_experiment,
                          allow_prompt=bool(decision and not decision.menu_control
                                            and not decision.defer_prompt and not in_traversal),
                          intercept=decision.intercept if decision else None,
                          on_loss=decision.on_loss if decision else None,
                          captured_ms=self.last_view_ms, measuring=measuring,
                          carried_standby=carried_standby,
                          combat_active=combat_active,
                          explicit_counters=explicit_counters)
        if decision:
            if decision.guard is not None:
                self.strategy.default_guard = decision.guard
                self.episode.short.standby_guard = decision.guard
            for mid in decision.adopt_counters:
                counter = self.pending_counters[mid].model_copy(update={'authorized': True})
                self.strategy.detectors.motor.install_counter(mid, counter)
                live_move = self.episode.clock.moves.get(mid)
                if live_move is not None:
                    live_move.counter = counter
            for prop in decision.move_counters:
                counter = prop.to_move_counter(self.controls, authorized=True)
                if counter is not None:
                    self.strategy.detectors.motor.install_counter(prop.move_id, counter)
                    live_move = self.episode.clock.moves.get(prop.move_id)
                    if live_move is not None:
                        live_move.counter = counter
            if decision.study_controls:
                self.study.keep(self.current.frame, self.current_image)
            self.selections.append(dict(frame=self.current.frame, policy=generation, decision=receipt.decision,
                                        player_assisted_before=self.current.player_assisted,
                                        player_actions_before=self.current.player_actions,
                                        actor_actions_before=self.current.actor_actions,
                                        withheld_before=self.current.withheld,
                                        effects_before=self.effects, kind=decision.kind, summary=decision.summary, advice_source=receipt.source,
                                        course_source=self.course['source'] if self.course else None,
                                        course_state=self.course['state'] if self.course else None,
                                        pending_question=(self.navigator.probes.current['source']
                                                          if self.navigator and self.navigator.probes.current else None),
                                        adopted=(decision.used_advice if 'used_advice' in decision.model_fields_set else None),
                                        lesson=decision.lesson,
                                        guard=decision.guard.model_dump() if decision.guard else None,
                                        defer_guard=decision.defer_guard,
                                        armed_loss=decision.on_loss is not None,
                                        signal_ids=decision.arm_now, cue_count=len(cues),
                                        intercept=decision.intercept.model_dump(exclude_defaults=True)
                                        if decision.intercept else None,
                                        same_frame_branch=branch, trial=decision.trial.rule if decision.trial else None,
                                        chosen_ms=round((perf_counter()-self.current.captured)*1000)))

    def _remember_views(self, passages):
        fresh = [row for row in passages if row['after'] > self.preserved_through
                 and (row['credited'] or row.get('observed_passage')) and row['effect'] == 'crossed']
        if fresh:
            needed = {row[k] for row in fresh for k in ('before', 'after')}
            self.strategy.atlas.observe(dict(history=fresh), {i: base64.b64decode(data, validate=True)
                                                              for i, data in self.frames if i in needed})
            self.preserved_through = max(p['after'] for p in fresh)

    def remember(self, progress):
        self.strategy.remember(progress)
        self._remember_views(progress.get('history', []))

    def report(self, assistance):
        history = assistance.get('progress', {}).get('history', [])
        intervals = {r['comparison']['after']: r['comparison'] for r in assistance.get('reviews', [])
                     if 'comparison' in r}
        # Recent comparisons also hold the raw player spans. Earlier spans are already recorded
        # with the next decision. Do not copy those spans into the prompt history a second time.
        intervals.update({r['after']: r for r in history})
        delayed = {r['input_at']: r for r in intervals.values() if r['input_at'] != r['after']}
        players = {r['decision']: r.get('player_actions_before') for r in self.selections}
        entries = []
        for item in self.selections:
            policy = item['policy']
            actual = (self.episode.short.receipts[policy].report() if policy is not None
                      else dict(observed_controls=[], first_edge_ms=None, dispatch=None))
            # Only match the immediately following visual comparison. A later result might
            # concern an unrelated policy. A coincidence is not a causal treatment effect.
            index = item['decision']+1
            follow = intervals.get(index)
            if follow and (follow['input_at'] != index or follow['before'] != item['decision']):
                follow = None
            later = delayed.get(index)
            delayed_result = ({k: later[k] for k in ('after', 'effect', 'evidence', 'credited')}
                              if later and later['before'] == item['decision'] else None)
            entries.append(dict(item, **actual, delayed_result=delayed_result,
                                subsequent_credited=follow.get('credited') if follow else None,
                                player_assisted_after=follow.get('player_assisted', False) if follow else None,
                                player_actions_after=follow.get('player_actions', players.get(index)) if follow else None,
                                subsequent_effect=follow.get('effect') if follow else None,
                                subsequent_evidence=follow.get('evidence') if follow else None))
        return entries
