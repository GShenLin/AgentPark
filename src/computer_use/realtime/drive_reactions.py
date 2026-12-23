"""Resolve visual events into actor-authorized chunks. No native input or device access."""
from __future__ import annotations

from typing import Literal

from .action_space import ActionChunk, ChunkAction, CombatReflex
from .camera_motion import CameraMotion
from .chunk_runner import ChunkRunner
from .cue_rechecks import CueRechecks
from .directions import STANDARD
from .drive_contracts import Drive
from .drive_feedback import HoldHistory
from .gauge import GaugeProgress
from .gauge_attempts import GaugeAttempts


class DriveReactions:
    def __init__(self, chunks: ChunkRunner, config: CombatReflex, on_depletion, *, camera: CameraMotion):
        self.camera = camera
        self.movement = STANDARD.keys
        self.chunks, self.config, self.on_depletion = chunks, config, on_depletion
        self.gauge_fired = self.watch_fired = False
        self.release_armed = False
        self.meters: tuple[GaugeProgress, ...] = ()
        self.depletions: list[dict] = []
        self.relocations: list[dict] = []
        self.relocated: int | None = None
        self.attempts = GaugeAttempts(None)
        self.no_drop_events: list[dict] = []
        self.status_revision = self.hit_events = self.threat_events = 0
        self._status_frame = None
        self.holds = HoldHistory()
        self.rechecks = CueRechecks()
        self.last_icon = None
        self.icon_events: list[dict] = []

    def interrupted(self):
        self.holds.clear()
        self.rechecks.clear()
        self.chunks.evidence.clear()

    def retire_stale_policy(self, *, keep_rechecks_from: int | None = None) -> None:
        """Clear active per-policy gauge/no-depletion arms without erasing telemetry history or fresh authorized rechecks."""
        self.gauge_fired = False
        self.watch_fired = False
        self.release_armed = False
        self.meters = ()
        self.relocated = None
        self.attempts = GaugeAttempts(None)
        self.holds.clear()
        if keep_rechecks_from is not None:
            self.rechecks.retire_before(keep_rechecks_from)
        else:
            self.rechecks.clear()

    def arm(self, drive: Drive, now: float, *, generation: int, continuing_cues: bool = False,
            measured_chunk: bool = False, source_frame: int = -1, stale_change=None,
            prompt_reading=None, prompt_frame: int | None = None,
            prompt_confirmed_ms: int | None = None, prompt_received_ms: int | None = None,
            observed_ms: int | None = None, activated_ms: int | None = None) -> str | None:
        self.watch_fired = False
        if not continuing_cues:
            self.rechecks.clear()
        if drive.on_gauge or self.attempts.rule != drive.on_no_depletion:
            self.attempts = GaugeAttempts(drive.on_no_depletion)
        if drive.on_gauge and not self.release_armed:
            self.gauge_fired = False
            self.relocated = None
            self.meters = ()
        return self.chunks.set_policy(
            drive.chunk, drive.cues, now, generation=generation, wait_ms=drive.chunk_wait_ms,
            measured=measured_chunk and self.gauge_fired and self.release_armed,
            source_frame=source_frame, requires_unchanged=drive.chunk_requires_unchanged,
            stale_change=stale_change,
            prompt_control=(drive.chunk_prompt.control if drive.chunk_prompt is not None else None),
            prompt_reading=prompt_reading, prompt_frame=prompt_frame,
            prompt_confirmed_ms=prompt_confirmed_ms, prompt_received_ms=prompt_received_ms,
            observed_ms=observed_ms, activated_ms=activated_ms,
        )

    def record_edge(self, key, down: bool, now: float, *, origin: str | None = None, reflex=None,
                    press_ms: int | None = None):
        self.holds.record(key, down, now)
        if self.gauge_fired and key not in self.movement:
            for meter in self.meters:
                meter.record_edge(key, down)
        active = self.chunks.reflex
        is_reflex_press = bool(
            down and reflex is not None and reflex is active and origin == f'reflex:{reflex.reason}'
        )
        active_event = reflex.event if (is_reflex_press and reflex.event) else None
        if is_reflex_press:
            source = reflex.reason
        elif origin == 'chunk' and active is None and self.chunks.base is not None:
            source = 'base'
        else:
            source = origin
        self.chunks.evidence.record_edge(
            key, down, now, active_event=active_event, source=source,
            reflex_triggers=self.chunks.reflex_triggers,
        )
        if down:
            if self.gauge_fired:
                self.attempts.press(key, now, base=active is None)
            if origin is not None:
                self.chunks.record_press(key, origin=origin, reflex=reflex, press_ms=press_ms)

    def observe_status(self, signal, now: float, *, generation: int | None = None) -> bool:
        if signal.seq == self._status_frame:
            return False
        self._status_frame = signal.seq
        match = signal.match
        policy = generation if generation is not None else getattr(match, 'generation', None)
        cfg = self.config
        changed = match.status_revision != self.status_revision
        if changed:
            self.status_revision = match.status_revision
            self.hit_events += 1
            if cfg.on_hit == 'chunk' and cfg.hit_chunk is not None:
                self.chunks.trigger_reflex(cfg.hit_chunk, 'hit_reflex', now, cooldown_ms=cfg.hit_cooldown_ms,
                                           source_frame=signal.seq, generation=policy)
        if match.threat_flash:
            self.threat_events += 1
            if cfg.on_threat_flash is not None:
                self.chunks.trigger_reflex(cfg.on_threat_flash, 'threat_reflex', now,
                                           cooldown_ms=cfg.threat_cooldown_ms, source_frame=signal.seq,
                                           generation=policy)
        return changed

    def replacement(self, drive: Drive, reaction: Literal['enter', 'icon_stop']) -> Drive:
        if reaction == 'enter':
            return Drive(view='pan', keys=[], cues=drive.cues, watch=drive.watch,
                         icon_watch=drive.icon_watch, chunk=drive.on_gauge.action)
        # The press is already on the single writer's timeline. Drop the approach
        # so neither movement nor the previous attack loop can resume at release.
        return Drive(view='pan', keys=[], cues=drive.cues, watch=drive.watch, review_ms=self.icon_events[-1]['review_after_ms'])

    def observe_loss(self, signal, now) -> Literal['end_gauge_action', 'notice'] | None:
        reading = signal.match.gauge
        if not (self.gauge_fired and reading and reading.lost):
            return None
        self.gauge_fired = self.release_armed = False
        levels = [meter.closing_levels(signal.captured) for meter in self.meters]
        self.meters = ()
        self.attempts = GaugeAttempts(None)
        owner = self.chunks.base
        effect = self.chunks.end_gauge_action()
        self.chunks.gauge_losses.append(dict(frame=signal.seq, policy=signal.match.generation,
                                             age_ms=round((now-signal.captured)*1000, 2),
                                             levels=levels, relocated=self.relocated, effect=effect,
                                             retired_chunk=owner.generation if effect == 'end_gauge_action' else None))
        self.relocated = None
        return effect

    def observe(self, drive: Drive, signal, now: float, *,
                pending: bool, unavailable: frozenset[str] = frozenset()) -> Literal['enter', 'refresh', 'icon_stop'] | None:
        match = signal.match
        self.chunks.expire_overdue_reflex(now)
        self.chunks.observe_clearance(drive.cues, signal)
        self.chunks.evidence.observe(drive.cues, signal, reflex_triggers=self.chunks.reflex_triggers)
        reading = match.gauge
        entered = refresh = False
        trigger = drive.on_gauge
        if trigger and reading and reading.entered and not (reading.lost or reading.pending_entry or pending):
            self.gauge_fired = entered = True
            self.release_armed = trigger.release_on_loss_ms is not None
            self.meters = ()
            self.relocated = None
            self.attempts = GaugeAttempts(drive.on_no_depletion)
            self.chunks.begin_gauge_action(trigger.action, signal, now)
            if trigger.depletion_step is not None:
                self.meters = tuple(GaugeProgress(trigger, item.fill) for item in reading.levels)
        if drive.cues:
            active = self.chunks.reflex
            rank = active.priority_at(now) if active else 0
            selected = None
            for edge, crossing in self.rechecks.candidates(drive.cues, signal, rank):
                cue = drive.cues[edge.index]
                hold = self.holds.match(cue.after_hold, signal.captured) if cue.after_hold else None
                if selected is not None:
                    if selected > cue.priority and not crossing and (not cue.after_hold or hold):
                        self.rechecks.blocked(cue, edge.index, signal, ready_at=self.chunks.cue_ready_at(cue))
                    continue
                self.rechecks.pending.pop(edge.index, None)
                if cue.after_hold and hold is None:
                    continue
                source_frame = crossing.source_frame if crossing is not None else signal.seq
                event = self.chunks.respond_to_cue(
                    cue, edge, signal, now, unavailable=unavailable, source_frame=source_frame,
                )
                if crossing:
                    event.update(rechecked_from=crossing.frame,
                                 rechecked_ms=round((signal.captured-crossing.captured)*1000))
                if event['state'] in ('lower_priority', 'cooldown') and not crossing:
                    self.rechecks.blocked(cue, edge.index, signal, ready_at=self.chunks.cue_ready_at(cue))
                if hold:
                    event['after_hold'] = hold
                if event['triggered']:
                    if cue.end_pan:
                        outstanding = self.camera.end_pan(drive)
                        if outstanding:
                            event['cancelled_pan_counts'] = outstanding
                    if cue.refresh_review:
                        event['refresh_review'] = refresh = True
                    self.rechecks.triggered(cue, edge.index, signal, now, event, crossing)
                    self.chunks.evidence.begin(event, drive.cues, signal, reflex_triggers=self.chunks.reflex_triggers)
                    selected = cue.priority
        if self.gauge_fired and self.meters:
            levels = reading.levels if reading else (None,) * len(self.meters)
            moved = dropped = False
            if reading and reading.remaining_index is not None and self.relocated is None:
                moved = True
                self.relocated = i = reading.remaining_index
                region = self.meters[i].config.remaining_bar.region
                after = levels[i].anchored_fill
                self.meters[i].relocate(after)
                self.relocations.append(dict(frame=signal.seq, index=i, fill=after, policy=match.generation,
                                             region=(region.x, region.y, region.width, region.height)))
                refresh = True
            for index, (meter, level) in enumerate(zip(self.meters, levels, strict=True)):
                evidence = meter.update(level, signal.seq, signal.captured)
                if evidence:
                    region = (meter.config.remaining_bar.region if index == self.relocated
                              else meter.config.regions[index])
                    evidence.update(index=index, region=(region.x, region.y, region.width, region.height))
                    dropped = True
                    self.depletions.append(evidence)
                    if self.on_depletion:
                        self.on_depletion(evidence)
            visible = any(level and level.anchored_fill is not None for level in levels)
            self.attempts.observe(signal.captured, visible=visible, dropped=dropped, moved=moved)
            if (not pending and not (reading and reading.pending_entry)
                    and self.chunks.reflex is None and self.attempts.due(signal.captured)
                    and all(meter.since is None for meter in self.meters)):
                action = self.attempts.rule.action
                event = dict(frame=signal.seq, policy=match.generation, presses={}, state='active',
                             control=action.steps[0].control, before=self.attempts.snapshot(signal.captured))
                if self.chunks.trigger_reflex(action, 'no_depletion', now, cooldown_ms=0, event=event):
                    self.attempts.spent = True
                    self.no_drop_events.append(event)
                    refresh = True
        if not entered and not pending and drive.icon_watch and match.icon_hit and match.icon_hit is not self.last_icon:
            hit = match.icon_hit
            active = self.chunks.reflex
            if not active or not active.priority_at(now):
                binding = drive.icon_watch.bindings[hit.index]
                step = ChunkAction(control=binding.control, duration_ms=binding.hold_ms)
                event = dict(frame=signal.seq, policy=match.generation, name=binding.name, score=hit.score,
                             center=hit.center, age_ms=round((now-signal.captured)*1000, 2),
                             presses={}, state='active', control=binding.control)
                if self.chunks.trigger_reflex(ActionChunk(steps=[step]), 'icon', now, cooldown_ms=0, event=event):
                    self.last_icon = hit
                    self.icon_events.append(event)
                    if drive.icon_watch.finish_after_ms is not None:
                        event['review_after_ms'] = binding.hold_ms + drive.icon_watch.finish_after_ms
                        self.chunks.end_base('icon_stop')
                        return 'icon_stop'
        elif not entered and match.watch_triggered and not self.watch_fired and drive.watch is not None:
            self.watch_fired = True
            action = ChunkAction(control=drive.watch.control, duration_ms=drive.watch.hold_ms)
            self.chunks.trigger_reflex(ActionChunk(steps=[action]), 'watch_reflex', now, cooldown_ms=150,
                                       source_frame=signal.seq, generation=match.generation)
        if entered:
            return 'enter'
        return 'refresh' if refresh else None
