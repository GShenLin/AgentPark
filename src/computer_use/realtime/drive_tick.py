"""Resolve tracking, active inputs and camera motion for one live drive tick."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .camera_motion import MAX_CAMERA_STEP_SEC
from .combat_observation import explicit_combat_intent
from .drive_contracts import (
    Drive, DriveMatch, LIVE_EDGE_MAX_AGE, NAV_TRACKING_LOSS_TIMEOUT,
    TRACKING_LOSS_TIMEOUT, resolve_wanted_controls, select_attack_button,
)
from .drive_dispatch import apply_controls, prepare_unstarted_followup_holds, record_dispatch
from .short_horizon import WRITER_TICK_MS

if TYPE_CHECKING:
    from .drive import DriveScheduler


def _chunk_blocks_stillness(writer: DriveScheduler, d: Drive) -> bool:
    """Keep stillness disabled for active, repeating, non-directional/mixed, or combat-associated chunks."""
    chunk = d.chunk
    if chunk is None:
        return False
    if writer._chunk_skipped_gen is not None and writer._chunk_skipped_gen == writer.generation:
        return False
    if chunk.repeat or writer.chunks.base is not None:
        return True
    if writer.policy_combat or explicit_combat_intent(d) or writer.measured_chunk == writer.generation:
        return True
    short = writer.short
    if (
        short is not None
        and short.generation == writer.generation
        and (
            short.trial is not None
            or short.on_loss is not None
            or short.motion is not None
            or short.appointment is not None
            or short.pending is not None
        )
    ):
        return True
    movement = writer.directions.keys
    controls = chunk.controls_used()
    return not controls or not controls.issubset(movement)


def advance_drive(writer: DriveScheduler, d: Drive, signal, now: float, cancelled):
    dt = min(now - writer.last_tick, MAX_CAMERA_STEP_SEC)
    writer.last_tick = now
    writer.next_deadline = now + WRITER_TICK_MS / 1000
    match: DriveMatch = signal.match
    offset_x = match.offset
    coasting = match.coasting if d.view == 'track' else False
    has_aim = d.view == 'track' and offset_x is not None
    found = has_aim and not coasting
    nav_running = d.view == 'track' and writer.directions.forward in d.keys and d.button is None
    # During non-combat forward run or active combat chunk, brief occlusion/animation holds heading steady
    # instead of jerking the camera sideways at sweep speed.
    searching = (d.view == 'search') or (
        d.view == 'track' and not has_aim and not nav_running and d.chunk is None and not writer.reactions.gauge_fired
    )
    if not found and writer.visible:
        writer.losses += 1
    if d.view == 'track' and not has_aim:
        if writer.lost_at is None:
            writer.lost_at = now
        elif writer.scan_until is None and now-writer.lost_at >= (
                NAV_TRACKING_LOSS_TIMEOUT if nav_running else TRACKING_LOSS_TIMEOUT):
            writer.scan_until = now + 2.5
            writer.visual.publish('tracking_lost', signal, writer.generation, effect='suspend_target_approach')
        if writer.scan_until is not None and now >= writer.scan_until:
            searching = False
    elif writer.scan_until is not None:
        writer.visual.publish('reacquired', signal, writer.generation, effect='resume_tracking', urgent=False)
        writer.lost_at = writer.scan_until = None
    else:
        writer.lost_at = None
    if found and (writer.searching or writer.coasting):
        writer.recovered += 1
    writer.visible, writer.coasting, writer.searching = found, coasting, searching

    base_chunk = writer.chunks.base
    if base_chunk is not None and base_chunk.requires_unchanged and not base_chunk.has_dispatched_press:
        stale_changes = writer.visual.state_changes_after(base_chunk.source_frame)
        for stale in stale_changes:
            writer.apply_recorded_state_change(stale)
    base_chunk = writer.chunks.base
    if base_chunk is not None and base_chunk.requires_prompt and not base_chunk.has_dispatched_press:
        writer.observe_prompt_gate(signal)
    tick_down = frozenset(writer.down)
    transferred_held, defer_plan = prepare_unstarted_followup_holds(writer)

    def plan_controls():
        planned_d = d
        chunk_controls, suppress_move = writer.chunks.active_controls(now)
        policy_chunk = getattr(writer, '_policy_chunk_state', None)
        if policy_chunk is not None:
            if writer.chunks.base is policy_chunk:
                if (not policy_chunk.has_dispatched_press
                        and isinstance(policy_chunk.admission, dict)
                        and policy_chunk.admission.get('state') in ('waiting', 'waiting_prompt')
                        and writer._policy_timing is not None
                        and writer._policy_timing.chunk_outcome in (None, 'waiting', 'waiting_prompt')):
                    writer._policy_timing.mark_chunk_outcome(policy_chunk.admission['state'])
            else:
                writer._finalize_unstarted_policy_chunk('no_press')
        if writer.short and writer.short.guard and writer.chunks.reflex is None and writer.chunks.base is not None:
            # Pause non-movement base actions only right before a scheduled timed_guard
            # so the rising edge lands cleanly without stripping baseline Actor defense.
            if writer.short.imminent_guard(now):
                chunk_controls = chunk_controls.intersection(writer.directions.keys)
        confirmed = writer.seen >= 2 or planned_d.button in tick_down
        keys_expired = planned_d.keys_ms is not None and now >= writer._policy_started_at + planned_d.keys_ms / 1000
        in_combat = bool(
            writer.reactions.gauge_fired
            or planned_d.button is not None
            or _chunk_blocks_stillness(writer, planned_d)
            or (
                writer.short is not None
                and (
                    writer.short.guard is not None
                    or (writer.short.generation == writer.generation and writer.short.combat_active)
                )
            )
        )
        detour_preempted = bool(
            (writer.chunks.reflex is not None and writer.chunks.reflex.reason != 'stillness')
            or writer.stillness_preempted_by_combat()
        )
        if in_combat or detour_preempted or match.hit_detected:
            writer.camera.cancel_stillness_turn()
            writer.clear_stillness_wait()
        elif writer._stillness_wake_at is not None and now >= writer._stillness_wake_at:
            if writer._stillness_resume_pending:
                writer._stillness_resume_pending = False
                writer.travel.resume(now)
            if signal.captured >= writer._stillness_wake_at:
                writer.clear_stillness_wait()
                writer._stillness_refreshed_gen = writer.generation
                writer.visual.publish(
                    'stillness', signal, writer.generation,
                    effect=writer._stillness_wake_effect, urgent=True, refresh_review=False,
                )
        if not keys_expired and not in_combat:
            allow_sustained = bool(
                planned_d.view == 'pan' and (planned_d.keys_ms is not None or writer.short is not None)
            )
            turn_done = max(writer._policy_started_at + planned_d.turn_end_ms / 1000, writer._stillness_turn_end)
            stopped_now, started_reflex = writer.travel.on_stillness(
                planned_d, signal, turn_done, now=now, chunks=writer.chunks,
                busy=suppress_move or writer.pending is not None or writer.chunks.suppressing_base,
                allow_sustained=allow_sustained)
            if started_reflex:
                chunk_controls, suppress_move = writer.chunks.active_controls(now)
            if stopped_now:
                first_stop = not writer.travel.resumed
                inspect = match.inspection_yaw if not detour_preempted and not match.hit_detected else 0
                yaw = (planned_d.stillness_yaw or inspect) if first_stop else 0
                if yaw:
                    writer.camera.trigger_stillness_turn(
                        yaw, elapsed=now-writer._policy_started_at, pan_ms=450,
                    )
                    writer._stillness_turn_end = now + 0.45
                    if writer.travel.interruptions:
                        writer.travel.interruptions[-1]['yaw'] = yaw
                        if inspect:
                            writer.travel.interruptions[-1]['inspection'] = True
                # The entire response owns movement, including gaps between steps.
                detour_ms = planned_d.on_stillness.duration_ms if started_reflex else 0
                if yaw:
                    # Wait for the first settled side view, as in a stationary pan.
                    detour_ms = max(detour_ms, 450 + (220 if inspect else 0))
                effect = 'stillness_response' if started_reflex or yaw else 'stopped_on_stillness'
                # Issue at most one stillness invalidation per policy so braking on a second wall stop
                # never aborts an already-fresh post-detour VLM review mid-flight.
                should_refresh = writer._stillness_refreshed_gen != writer.generation
                if should_refresh:
                    writer._stillness_refreshed_gen = writer.generation
                    writer.applied_seq = max(writer.applied_seq, signal.seq)
                if detour_ms > 0:
                    # Immediately retire any in-flight review based on pre-stillness frames so an old
                    # proposal cannot preempt the local escape, then wait for a post-detour frame to wake.
                    if should_refresh:
                        writer.visual.invalidate_review('stillness', frame=signal.seq)
                    writer._stillness_wake_at = now + detour_ms / 1000.0
                    writer._stillness_wake_effect = effect
                    writer._stillness_resume_pending = bool(planned_d.stillness_resume and first_stop)
                    writer._stillness_event_cursor = writer.visual.count
                else:
                    writer.visual.publish(
                        'stillness', signal, writer.generation,
                        effect=effect, urgent=should_refresh, refresh_review=should_refresh,
                    )
        keys_expired = keys_expired or writer.travel.stopped
        button = select_attack_button(planned_d, match, found=found, confirmed=confirmed,
                                      down=tick_down, directions=writer.directions)
        if writer.scan_until is not None and writer.directions.forward in planned_d.keys:
            planned_d = planned_d.model_copy(update=dict(keys=[key for key in planned_d.keys if key != writer.directions.forward]))
        aligning_turn = (
            writer._turn_align_sec > 0.0
            and now < writer._policy_started_at + writer._turn_align_sec
            and writer.directions.forward in planned_d.keys
        )
        # When setting off toward a peripheral passage, let the camera rotate
        # before walking. Once moving, continue steering without oscillating.
        if (nav_running and planned_d.travel and planned_d.keys == [writer.directions.forward]
                and planned_d.keys_ms is None and not in_combat and not writer.policy_combat
                and not planned_d.chunk and not writer.chunks.reflex and not keys_expired
                and not writer.travel.resumed
                and writer.directions.forward not in tick_down):
            if found and match.box_norm and not writer.aim_disabled:
                # Offset is in half-viewport units. Subtract half the box width.
                edge = abs(match.offset) - match.box_norm[2]
                if edge > .5:
                    writer.travel.aligning_landmark = True
                elif edge <= .25:
                    writer.travel.aligning_landmark = False
            aligning_turn |= writer.travel.aligning_landmark
        if aligning_turn:
            # Withhold ALL movement & sprint/dodge modifiers while pivoting so dual-purpose
            # sprint/dodge keys (e.g. shift) never trigger an unintended roll into a wall.
            planned_d = planned_d.model_copy(update=dict(keys=[]))
        if writer.button_released or (writer.chunks.suppressing_base and suppress_move):
            button = None
        origins = {}
        wanted, writer._facing_align_until = resolve_wanted_controls(
            planned_d, origins=origins, button=button, chunk_controls=chunk_controls, suppress_move=suppress_move,
            directions=writer.directions, automatic_steps=writer.short is None and not planned_d.travel and writer.scan_until is None,
            found=found, is_reflex_chunk=bool(writer.chunks.reflex), down=tick_down,
            scope_controls=getattr(writer.scope, 'controls', ()),
            yaw_since_move=writer._yaw_since_move, facing_align_until=writer._facing_align_until,
            next_press=writer.next_press, release_at=writer.release_at, now=now, match=match, keys_expired=keys_expired,
        )
        was_arrived = writer._arrived
        writer._arrived = (was_arrived and planned_d.travel and nav_running) or (
            nav_running and found and writer.scan_until is None and not aligning_turn
            and writer.directions.forward not in wanted and not (suppress_move or keys_expired)
        )
        if planned_d.travel and writer._arrived and not was_arrived:
            # A passed landmark can shrink or drift onto a different object.
            # End this approach until the next policy takes over.
            writer.travel.stopped = True
            writer.aim_disabled = True
            writer.visual.publish(
                'arrived', signal, writer.generation, effect='reached_landmark', urgent=True, refresh_review=True,
            )
        return wanted, origins, button, planned_d

    if defer_plan:
        if not apply_controls(writer, (), d, None, now, signal, cancelled, None,
                              transferred_held=transferred_held, plan_controls=plan_controls):
            return
    else:
        wanted, origins, button, planned_d = plan_controls()
        if not apply_controls(writer, wanted, planned_d, button, now, signal, cancelled, origins,
                              transferred_held=transferred_held):
            return

    writer.travel.observe(writer.down, now)
    direction = writer.down.intersection(writer.directions.keys)
    if d.travel:
        direction.update(writer.down.intersection(writer.travel.keys))
    moving_now = bool(direction)
    if moving_now:
        writer._yaw_since_move = 0.0

    skip_aim = writer.aim_disabled or (writer.travel.stopped and d.view == 'track' and writer.camera._stillness_turn is None)
    dx, dy, turning = (0, 0, False) if skip_aim else writer.camera.step(
        d, match, dt=dt, elapsed=now-writer._policy_started_at, now=now,
        searching=searching, search_step=writer.search_step,
    )
    if writer.detector is not None:
        writer.detector.record_motion(direction, turning, now)
    writer.active_time += dt
    writer.idle = 0.0 if (turning or writer.down) else writer.idle + dt
    writer.max_idle = max(writer.max_idle, writer.idle)
    if not turning:
        writer.last_turn = None
        return
    writer.turn_time += dt
    if not dx and not dy:
        return
    writer.device.check()
    if cancelled():
        writer.stop_reason = 'cancelled'
        return
    edge_age = writer.clock() - signal.captured
    if edge_age > LIVE_EDGE_MAX_AGE:
        return
    writer.device.relative(dx, dy)
    if writer.detector is not None and dx and d.survey and not d.pitch:
        writer.detector.record_survey_turn(dx)
    if writer.tracker_cfg.auto_calibrate and dx:
        writer.calibrator.record_turn(dx, now)
    record_dispatch(writer, None, dx=dx, dy=dy)
    if dx and not moving_now:
        writer._yaw_since_move += dx
    if writer.camera.sent(d, match, dx, dy):
        writer.aim_disabled = True
        writer.visual.publish('tracking_diverged', signal, writer.generation, effect='stop_camera_servo')
    writer.turns += 1
    writer.overlap += int(bool(writer.down))
    writer.max_age = max(writer.max_age, writer.clock() - signal.captured)
    if writer.last_turn is not None:
        writer.max_turn_gap = max(writer.max_turn_gap, now - writer.last_turn)
    writer.last_turn = now
