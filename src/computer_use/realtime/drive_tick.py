"""Resolve tracking, active inputs and camera motion for one live drive tick."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .camera_motion import MAX_CAMERA_STEP_SEC
from .drive_contracts import (
    Drive, DriveMatch, LIVE_EDGE_MAX_AGE, NAV_TRACKING_LOSS_TIMEOUT,
    TRACKING_LOSS_TIMEOUT, resolve_wanted_controls, select_attack_button,
)
from .drive_dispatch import apply_controls, record_dispatch
from .short_horizon import WRITER_TICK_MS

if TYPE_CHECKING:
    from .drive import DriveScheduler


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

    chunk_controls, suppress_move = writer.chunks.active_controls(now)
    if writer.short and writer.short.guard and writer.chunks.reflex is None and writer.chunks.base is not None:
        # Pause non-movement base actions only right before a scheduled timed_guard
        # so the rising edge lands cleanly without stripping baseline Actor defense.
        if writer.short.imminent_guard(now):
            chunk_controls = chunk_controls.intersection(writer.directions.keys)
    confirmed = writer.seen >= 2 or d.button in writer.down
    keys_expired = d.keys_ms is not None and now >= writer._policy_started_at + d.keys_ms / 1000
    in_combat = bool(
        writer.reactions.gauge_fired
        or d.button is not None
        or d.chunk is not None
        or (writer.short is not None and writer.short.guard is not None)
    )
    if in_combat:
        writer._stillness_wake_at = None
        writer._stillness_resume_pending = False
    elif writer._stillness_wake_at is not None and now >= writer._stillness_wake_at:
        writer._stillness_wake_at = None
        if writer._stillness_resume_pending:
            writer._stillness_resume_pending = False
            writer.travel.resume(now)
        writer._stillness_refreshed_gen = writer.generation
        writer.visual.publish(
            'stillness', signal, writer.generation,
            effect=writer._stillness_wake_effect, urgent=True, refresh_review=True,
        )
    if not keys_expired and not in_combat:
        allow_sustained = bool(
            d.view == 'pan' and (d.keys_ms is not None or writer.short is not None)
        )
        turn_done = max(writer._policy_started_at + d.turn_end_ms / 1000, writer._stillness_turn_end)
        stopped_now, started_reflex = writer.travel.on_stillness(
            d, signal, turn_done, now=now, chunks=writer.chunks,
            busy=suppress_move or writer.pending is not None or writer.chunks.suppressing_base,
            allow_sustained=allow_sustained)
        if started_reflex:
            chunk_controls, suppress_move = writer.chunks.active_controls(now)
        if stopped_now:
            first_stop = not writer.travel.resumed
            if d.stillness_yaw and first_stop:
                writer.camera.trigger_stillness_turn(
                    d.stillness_yaw, elapsed=now-writer._policy_started_at, pan_ms=450,
                )
                writer._stillness_turn_end = now + 0.45
                if writer.travel.interruptions:
                    writer.travel.interruptions[-1]['yaw'] = d.stillness_yaw
            detour_ms = 0
            if started_reflex and d.on_stillness:
                detour_ms = max(detour_ms, min(d.on_stillness.duration_ms, 550))
            if d.stillness_yaw and first_stop:
                detour_ms = max(detour_ms, 450)
            effect = 'stillness_response' if (started_reflex or (d.stillness_yaw and first_stop)) else 'stopped_on_stillness'
            if detour_ms > 0:
                # Let the short Actor-authored escape step/turn finish so the refreshed review sees the cleared view.
                writer._stillness_wake_at = now + detour_ms / 1000.0
                writer._stillness_wake_effect = effect
                writer._stillness_resume_pending = bool(d.stillness_resume and first_stop)
            else:
                # Issue at most one stillness refresh per policy so braking on a second wall stop
                # never aborts an already-fresh post-detour VLM review mid-flight.
                should_refresh = writer._stillness_refreshed_gen != writer.generation
                if should_refresh:
                    writer._stillness_refreshed_gen = writer.generation
                writer.visual.publish(
                    'stillness', signal, writer.generation,
                    effect=effect, urgent=should_refresh, refresh_review=should_refresh,
                )
    keys_expired = keys_expired or writer.travel.stopped
    button = select_attack_button(d, match, found=found, confirmed=confirmed,
                                  down=writer.down, directions=writer.directions)
    if writer.scan_until is not None and writer.directions.forward in d.keys:
        d = d.model_copy(update=dict(keys=[key for key in d.keys if key != writer.directions.forward]))
    aligning_turn = (
        writer._turn_align_sec > 0.0
        and now < writer._policy_started_at + writer._turn_align_sec
        and writer.directions.forward in d.keys
    )
    if aligning_turn:
        # Withhold ALL movement & sprint/dodge modifiers while pivoting so dual-purpose
        # sprint/dodge keys (e.g. shift) never trigger an unintended roll into a wall.
        d = d.model_copy(update=dict(keys=[]))
    if writer.button_released or (writer.chunks.suppressing_base and suppress_move):
        button = None
    origins = {}
    wanted, writer._facing_align_until = resolve_wanted_controls(
        d, origins=origins, button=button, chunk_controls=chunk_controls, suppress_move=suppress_move,
        directions=writer.directions, automatic_steps=writer.short is None and not d.travel and writer.scan_until is None,
        found=found, is_reflex_chunk=bool(writer.chunks.reflex), down=writer.down,
        scope_controls=getattr(writer.scope, 'controls', ()),
        yaw_since_move=writer._yaw_since_move, facing_align_until=writer._facing_align_until,
        next_press=writer.next_press, release_at=writer.release_at, now=now, match=match, keys_expired=keys_expired,
    )
    was_arrived = writer._arrived
    writer._arrived = (
        nav_running and found and writer.scan_until is None and not aligning_turn
        and writer.directions.forward not in wanted and not (suppress_move or keys_expired)
    )
    if d.travel and writer._arrived and not was_arrived:
        writer.visual.publish(
            'arrived', signal, writer.generation, effect='reached_landmark', urgent=True, refresh_review=True,
        )

    if not apply_controls(writer, wanted, d, button, now, signal, cancelled, origins):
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
