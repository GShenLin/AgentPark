"""Measure the first forward hold and watch the route during slow deliberation."""
from __future__ import annotations

from collections import deque
from time import perf_counter

from .forward_geometry import ForwardCalibration
from .terrain import Terrain


class RouteEvidence:
    """Only a change sustained across distinct, consecutive samples can stop travel."""

    def __init__(self):
        self.epoch = self.last = self.candidate = self.surface = None

    def observe(self, terrain: Terrain, at, epoch, axis):
        if self.epoch != epoch or self.last is None or not 0 < at-self.last <= .65:
            self.candidate = self.surface = None
        self.last, self.epoch = at, epoch
        cause = None
        if terrain.divider:
            cause = 'split_around_obstacle'
        elif axis is not None:
            x = axis*terrain.width
            # At a landing the ground run can end at the bottom of the view
            # while the continuation remains visible farther to one side.
            stairs = terrain.transitions
            if (stairs and self.candidate in ('path_left', 'path_right')
                    and not any(c.stairs for c in terrain.corridors)):
                if self.candidate == 'path_left' and all(a+b < x for a, _, b, _ in stairs):
                    cause = 'path_left'
                if self.candidate == 'path_right' and all(a > x for a, _, _, _ in stairs):
                    cause = 'path_right'
        if cause is None and axis is not None and terrain.corridors:
            # A lateral opening is a reason to inspect, not proof of a turn.
            left = max(c.right for c in terrain.corridors) < x - .08*terrain.width
            right = min(c.left for c in terrain.corridors) > x + .08*terrain.width
            if left or right:
                cause = 'path_left' if left else 'path_right'
            elif any(c.left <= x <= c.right for c in terrain.corridors):
                current = next(c.stairs for c in terrain.corridors if c.left <= x <= c.right)
                if self.surface is True and not current:
                    cause = 'landing'
                else:
                    self.surface = current
        previous, self.candidate = self.candidate, cause
        return cause if cause and previous == cause else None


def travel_epoch(engine):
    """Called under the input writer's condition before AND after inference."""
    w, signal = engine.scheduler, engine.signal
    if (not engine.active or engine.awaiting_foreground or not signal or engine.cancel.is_set()
            or signal.revision != engine.revision or w.paused_at is not None or w.pending is not None
            or w.policy_combat or w.reactions.gauge_fired or w.chunks.reflex or w.chunks.base
            or (w.short and (w.short.combat_active or w.short.guard or w.short.motion))
            or signal.match.generation != w.generation or signal.match.hit_detected
            or w.travel.stopped or w.visual.urgent):
        return None
    player = None
    if w.partner:
        player, held = w.partner.player.shared_state()
        if held:
            return None
    if not w.generation and not w.drive and not w.down:
        return (engine.revision, 0, player, None, None)
    d, start, key = w.drive, w.travel.held_since, w.directions.forward
    if (not d or not d.travel or d.view != 'pan' or d.keys != [key] or w.down != {key}
            or d.chunk or d.button or d.watch or d.icon_watch or d.cues or d.on_gauge
            or start is None or signal.captured < start
            or signal.captured < w.policy_started_at + d.turn_end_ms/1000 + .12):
        return None
    return (engine.revision, w.generation, player, start, key)


class RouteWatch:
    def __init__(self, models):
        self.models = models
        self.calibration = ForwardCalibration()
        self.evidence = RouteEvidence()
        self.samples = self.discarded = 0
        self.stops = deque(maxlen=32)
        self.recent = deque(maxlen=48)

    def interrupt(self, engine, epoch, source, cause):
        """A brake only. Physical release stays with the normal dispatch tick."""
        if not epoch or not epoch[-1] or travel_epoch(engine) != epoch:
            return False
        writer, signal = engine.scheduler, engine.signal
        if not 0 <= perf_counter()-source.captured <= engine.frame_age_limit:
            return False
        row = dict(source=source.seq, frame=signal.seq, policy=writer.generation, reason=cause)
        # Historical lateral evidence is not a recommendation. At the top of
        # stairs the side that was visible can reverse before the next review.
        reason = 'alignment_changed' if cause in ('path_left', 'path_right') else cause
        writer.travel.route_check = dict(row, reason=reason)
        writer.travel.stopped = True
        writer.applied_seq = max(writer.applied_seq, signal.seq)
        writer.visual.publish('route_check', signal, writer.generation, effect=reason,
                              urgent=True, refresh_review=True)
        self.stops.append(row)
        engine.condition.notify_all()
        return True

    def run(self, engine, detector):
        due = 0.
        cal = self.calibration
        while not engine.cancel.is_set():
            with engine.condition:
                frame = engine.latest_frame
                epoch = travel_epoch(engine)
                if (not frame or not epoch or frame.seq != engine.signal.seq or frame.captured < due
                        or (epoch[-1] is None and (cal.profile or len(cal.idle) == cal.idle.maxlen))):
                    if not epoch:
                        cal.reset_run()
                        self.evidence = RouteEvidence()
                    engine.condition.wait(.04)
                    continue
                due = frame.captured + .08
            image = detector.viewport(frame.pixels)
            if not cal.profile:
                cal.observe(image, frame.captured, frame.seq, epoch, epoch[-1])
                if epoch[-1] is None or (not cal.profile and frame.captured-epoch[-2] < .8):
                    continue
            # Don't queue an old camera frame behind terrain inference for
            # the Actor. A busy model gets the newest available frame next.
            terrain = self.models.predict(image, wait=False)
            if terrain is None:
                continue
            with engine.condition:
                age = perf_counter()-frame.captured
                if travel_epoch(engine) != epoch or age > engine.frame_age_limit:
                    self.discarded += 1
                    self.evidence = RouteEvidence()
                    continue
                self.samples += 1
                axis = cal.profile['axis_x'] if cal.profile else None
                cause = self.evidence.observe(terrain, frame.captured, epoch, axis)
                self.recent.append(dict(frame=frame.seq, policy=epoch[1], age_ms=round(1000*age),
                                        candidate=self.evidence.candidate, divider=terrain.divider,
                                        corridors=[(c.left, c.right) for c in terrain.corridors],
                                        width=terrain.width))
                if cause:
                    self.interrupt(engine, epoch, frame, cause)

    def guidance(self, state, width):
        p = self.calibration.profile
        text = ('\nFor a destination that requires standing on a surface, check where the feet are '
                'supported relative to that surface. A nearby landmark, moving subject or HUD change '
                'can be visible from another level. Require visible position evidence before done.')
        if p:
            text += (f"\nMeasured straight {p['control']} optical expansion axis x≈{round(width*p['axis_x'])} "
                    f"of {width}. Background velocities L {p['left']} R {p['right']} in viewport fractions/s "
                    "(y down). Perspective estimate only. Check against the current view.")
        elif not state.get('view'):
            text += ('\nFor initial calibration, if the way ahead is open, begin with straight forward '
                     'travel and a steady camera. The local observer will measure background motion. '
                     'If obstructed, inspect and align from rest first.')
        if check := state.get('route_check'):
            text += (f"\nLocal travel braked for {check['reason']}. Inspect this fresh image at the decision "
                     "point. The previous path may have ended. Identify the destination or the next "
                     "distinct landmark independently of floor patches. Compare exits on both sides "
                     "and ahead. Keep a visible goal in sight. For an uncertain side exit, inspect "
                     "from rest before committing movement. Recheck the destination after turning.")
        return text

    def stats(self):
        return dict(calibration=self.calibration.profile, measurement_pairs=self.calibration.attempts,
                    samples=self.samples, discarded=self.discarded, stops=list(self.stops), recent=list(self.recent))
