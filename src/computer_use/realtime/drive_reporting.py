"""Describe the live writer's measurements and decisions without scheduling inputs."""


from dataclasses import asdict

from .cue_diagnostics import merge_dispatch_skips
from .travel import copy_stillness_event


def _copy_settled_bars(settled: dict) -> dict:
    copied = {}
    for index, item in settled.items():
        row = dict(item)
        if 'source' in item:
            row['source'] = dict(item['source'])
        if 'intervening_presses' in item:
            row['intervening_presses'] = [dict(entry) for entry in item['intervening_presses']]
        copied[index] = row
    return copied


def _copy_cue_event(event: dict) -> dict:
    copied = dict(event)
    if 'presses' in event:
        copied['presses'] = dict(event['presses'])
    if 'observed_bars' in event:
        copied['observed_bars'] = {k: dict(v) for k, v in event['observed_bars'].items()}
    if 'settled_bars' in event:
        copied['settled_bars'] = _copy_settled_bars(event['settled_bars'])
    if 'action_order' in event:
        copied['action_order'] = [dict(item) for item in event['action_order']]
    return copied


def _pending_reaction_controls(reflex, now: float) -> list[dict]:
    if reflex is None or reflex.cleared_at is not None or reflex.past_first_press_deadline(now):
        return []
    skip_beat0 = reflex.beat0_expired(now)
    elapsed_ms = (now - reflex.started_at) * 1000.0
    pending = sorted(
        (round(start - elapsed_ms), step.control)
        for idx, step in enumerate(reflex.chunk.steps)
        if not (skip_beat0 and idx < len(reflex.step_roles) and reflex.step_roles[idx][0] == 0)
        for start, _ in step.windows()
        if now < reflex.started_at + start / 1000
    )
    return [dict(control=control, in_ms=in_ms) for in_ms, control in pending]


def build_drive_snapshot(scheduler) -> dict:
    m = scheduler.last_match
    now = scheduler.clock()
    snap = dict(
        view=scheduler.drive.view if scheduler.drive else None,
        stillness_detection=scheduler.tracker_cfg.stuck_detection,
        held=sorted(scheduler.down), searching=scheduler.searching, tracking=scheduler.visible,
        coasting=scheduler.coasting, turn_direction=scheduler.camera.direction, interrupts=scheduler.interrupts,
        last_interrupt=scheduler.last_interrupt,
        review_requested=scheduler.visual.urgent, visual_events=scheduler.visual.pending(),
        pulses=scheduler.pulses, turns=scheduler.turns, active_chunk=scheduler.chunks.active_label_at(now),
        hit_events=scheduler.reactions.hit_events, threat_events=scheduler.reactions.threat_events,
        reflex_triggers=scheduler.chunks.reflex_triggers,
        last_reflex=scheduler.chunks.last_reflex_reason,
        calibrated_yaw_gain=round(scheduler.camera.servo.calibrated_yaw_gain),
        watch_triggered=scheduler.reactions.watch_fired,
        consecutive_searches=getattr(scheduler, '_consecutive_searches', 0),
        arrived=getattr(scheduler, '_arrived', False),
        policy_elapsed_s=round(max(0.0, now - scheduler._policy_started_at), 1)
        if getattr(scheduler, '_policy_started_at', 0.0) else 0.0,
    )
    reflex = scheduler.chunks.live_reflex(now)
    response = scheduler.chunks.reaction_snapshot(now)
    if response is not None:
        pending = _pending_reaction_controls(reflex, now)
        if pending:
            response['pending_controls'] = pending
        snap['active_reaction'] = response
    if scheduler.chunks.admissions:
        recent = list(scheduler.chunks.admissions)[-2:]
        snap['chunk_waits'] = [dict(e, presses=dict(e['presses'])) for e in recent]
    if getattr(scheduler, '_policy_timing', None) is not None:
        snap['policy_timing'] = scheduler._policy_timing.snapshot()
    if scheduler.chunks.gauge_losses:
        snap['previous_gauge_loss'] = scheduler.chunks.gauge_losses[-1]
    if scheduler.reactions.icon_events:
        snap['recent_icons'] = [dict(e, presses=dict(e['presses'])) for e in scheduler.reactions.icon_events[-4:]]
    if scheduler.chunks.cue_events:
        fired = [event for event in scheduler.chunks.cue_events if event['triggered']]
        snap['recent_reactions'] = [
            dict(frame=e['frame'], control=e['control'], state=e['state'], presses=dict(e['presses']),
                 trigger=(e['pattern'], e['edge'], e['hue']), region=e['region'], threshold=e['threshold'],
                 cue_index=e['cue_index'], at_trigger=dict(e['levels']),
                 observed_bars={k: dict(v) for k, v in e.get('observed_bars', {}).items()},
                 **({'action_order': [dict(item) for item in e['action_order']]} if e.get('action_order') else {}),
                 **({'finished_at_ms': e['finished_at_ms']} if 'finished_at_ms' in e else {}),
                 **({'settled_bars': _copy_settled_bars(e['settled_bars'])} if e.get('settled_bars') else {}),
                 **({'centroid_xy': e['centroid_xy'], 'alternate': e['alternate']} if 'centroid_xy' in e else {}),
                 **({'attempt': e['attempt']} if 'attempt' in e else {}),
                 **({'cleared_ms': e['cleared_ms']} if 'cleared_ms' in e else {}),
                 **({'rechecked_from': e['rechecked_from'], 'rechecked_ms': e['rechecked_ms']}
                    if 'rechecked_from' in e else {}),
                 **({'after_hold': e['after_hold']} if 'after_hold' in e else {}))
            for e in fired[-3:]]
        skipped = [e for e in scheduler.chunks.cue_events if e['state'] == 'lower_priority']
        if skipped:
            snap['priority_skips'] = [{k: e[k] for k in ('frame', 'control', 'cue_index', 'blocked_by_frame')}
                                      for e in skipped[-2:]]
        snap['cooldown_skips'] = sum(e['state'] == 'cooldown' for e in scheduler.chunks.cue_events)
        coalesced = sum(e['state'] == 'coalesced' for e in scheduler.chunks.cue_events)
        if coalesced:
            snap['coalesced_cues'] = coalesced
    if scheduler.drive and scheduler.drive.on_gauge is not None:
        snap['armed_entry'] = scheduler.generation
    if scheduler.travel.history:
        snap['last_movement_handoff'] = scheduler.travel.history[-1]
    if scheduler.travel.interruptions:
        event = scheduler.travel.interruptions[-1]
        if event['policy'] == scheduler.generation:
            snap['last_stillness'] = copy_stillness_event(event)
    if scheduler.drive and (scheduler.drive.travel or scheduler.travel.stopped):
        if scheduler.travel.route_check:
            snap['travel'] = 'route_check'
            snap['route_check'] = scheduler.travel.route_check
        elif scheduler.travel.stopped:
            snap['travel'] = 'arrived' if snap['arrived'] else 'stopped_on_stillness'
        else:
            snap['travel'] = 'requested'
    if scheduler.drive and scheduler.drive.keys_ms is not None:
        elapsed = round((scheduler.clock() - scheduler._policy_started_at) * 1000)
        snap['keys_remaining_ms'] = max(0, scheduler.drive.keys_ms - elapsed)
    if m is not None:
        if m.resources:
            snap['resource_states'] = [asdict(r) for r in m.resources]
        if scheduler.suppressed:
            snap['withheld_states'] = scheduler.suppressed[-3:]
        if m.cue_levels:
            snap['bar_levels'] = dict(m.cue_levels)
        if m.cue_diagnostics and m.generation == scheduler.generation:
            snap['cue_diagnostics'] = merge_dispatch_skips(
                m.cue_diagnostics, scheduler.chunks.cue_events, scheduler.generation
            )
        if scheduler.drive and m.generation == scheduler.generation and scheduler.drive.cues:
            snap['cue_sources'] = [
                (c.region.x, c.region.y, c.region.width, c.region.height, c.hue, c.pattern,
                 'below' if c.below else 'rise' if c.rise else 'fall', c.below or c.rise or c.fall)
                for c in scheduler.drive.cues
            ]
        if m.gauge:
            snap.update(gauge_fill=round(m.gauge.fill, 3), gauge_triggered=scheduler.reactions.gauge_fired)
            if m.gauge.pending_entry:
                snap['monitoring_previous_goal'] = True
            meters = scheduler.reactions.meters
            if meters and m.generation == scheduler.generation:
                attempts = scheduler.reactions.attempts.snapshot(scheduler.clock())
                if attempts:
                    snap['without_drop'] = attempts
                remaining = m.gauge.remaining_index
                regions = meters[0].config.regions
                for i, (region, level, meter) in enumerate(zip(regions, m.gauge.levels, meters, strict=True)):
                    if remaining is not None:
                        if i != remaining:
                            continue
                        region = meter.config.remaining_bar.region
                        snap.update(remaining_index=i, gauge_fill=round(level.fill, 3))
                    row = dict(gauge_region=(region.x, region.y, region.width, region.height),
                               anchored_fill=level.anchored_fill, lowest_verified_fill=meter.best)
                    if i and remaining is None:
                        snap.setdefault('additional_gauges', []).append(row)
                    else:
                        snap.update(row)
        if m.counts_per_revolution:
            snap.update(
                counts_per_revolution=m.counts_per_revolution,
                counts_per_90deg=round(m.counts_per_revolution / 4),
                panorama_matches=m.panorama_matches,
            )
        if scheduler.calibrator.counts_per_half:
            snap['counts_per_half'] = round(scheduler.calibrator.counts_per_half)
        snap['tracker'] = m.tracker_backend
        snap['target_offset_xy'] = (
            [round(m.offset, 3), round(m.offset_y, 3) if m.offset_y is not None else 0.0]
            if m.offset is not None else None
        )
        snap['target_velocity'], snap['target_scale'], snap['stuck'] = list(m.velocity), m.scale_ratio, m.stuck
        if m.sector_flow_px is not None and (m.stuck or scheduler.travel.stopped):
            snap['sector_flow_px'] = list(m.sector_flow_px)
    return snap


def build_drive_stats(scheduler) -> dict:
    avg_tracker_ms = (
        round(scheduler.feedback.tracker_ms / scheduler.feedback.tracker_count, 2)
        if scheduler.feedback.tracker_count else 0.0
    )
    m = scheduler.last_match
    return dict(
        visual_events=list(scheduler.visual.history), withheld_states=scheduler.suppressed,
        mode='continuous', policies=scheduler.generation, held=scheduler.held,
        interrupts=scheduler.interrupts, last_interrupt=scheduler.last_interrupt,
        interrupted_policies=list(scheduler.feedback.interruptions),
        movement_evidence=list(scheduler.feedback.motion_history),
        movement_handoffs=list(scheduler.travel.history), stillness_stops=scheduler.travel.stops,
        stillness_events=[copy_stillness_event(e) for e in scheduler.travel.interruptions],
        discarded_reviews=scheduler.reviews_discarded, max_pause_ms=round(scheduler.max_pause * 1000),
        turns=scheduler.turns, turns_with_other_input=scheduler.overlap, pulses=scheduler.pulses,
        chunks_completed=scheduler.chunks.chunks_completed, reflex_triggers=scheduler.chunks.reflex_triggers,
        cue_events=[_copy_cue_event(e) for e in scheduler.chunks.cue_events], chunk_waits=list(scheduler.chunks.admissions),
        policy_timings=[t.snapshot() for t in getattr(scheduler, '_policy_timings', ())],
        cue_diagnostics=(
            merge_dispatch_skips(m.cue_diagnostics, scheduler.chunks.cue_events, scheduler.generation)
            if (m is not None and m.generation == scheduler.generation and m.cue_diagnostics)
            else ([] if (m is not None and m.generation == scheduler.generation)
                  else list(getattr(scheduler, 'last_cue_diagnostics', [])))
        ),
        gauge_events=list(scheduler.chunks.gauge_events),
        gauge_losses=list(scheduler.chunks.gauge_losses),
        gauge_relocations=list(scheduler.reactions.relocations),
        icon_events=list(scheduler.reactions.icon_events),
        no_depletion_events=list(scheduler.reactions.no_drop_events),
        verified_depletion=list(scheduler.reactions.depletions),
        hit_events=scheduler.reactions.hit_events, threat_events=scheduler.reactions.threat_events,
        stuck_events=scheduler.feedback.stuck_events, tracking_losses=scheduler.losses, reacquired=scheduler.recovered,
        tracker_backend=m.tracker_backend if m else 'none',
        tracker_provider=m.tracker_provider if m else 'none',
        avg_tracker_ms=avg_tracker_ms, calibrated_yaw_gain=round(scheduler.camera.servo.calibrated_yaw_gain),
        calibration_samples=scheduler.calibrator.samples,
        counts_per_revolution=m.counts_per_revolution if m else None,
        counts_per_half=round(scheduler.calibrator.counts_per_half) if scheduler.calibrator.counts_per_half else None,
        panorama_matches=m.panorama_matches if m else 0,
        max_turn_gap_ms=round(scheduler.max_turn_gap * 1000, 2), max_idle_ms=round(scheduler.max_idle * 1000, 2),
        turn_fraction=round(scheduler.turn_time / scheduler.active_time, 3) if scheduler.active_time else 0.0,
        max_turn_frame_age_ms=round(scheduler.max_age * 1000, 2),
    )
