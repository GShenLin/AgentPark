"""Native edge emission and attribution. Called only by the drive writer under its condition."""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..contracts import ControlBusy
from ..timed_input import Edge
from .drive_contracts import LIVE_EDGE_MAX_AGE

if TYPE_CHECKING:
    from .drive import DriveScheduler


def _reflex_requested(active, key: str, origins: dict[str, str] | None) -> bool:
    if active is None:
        return False
    if origins is None:
        return True
    return origins.get(key) in ('chunk', 'shared')


def _partner_yield_reason(partner, key: str) -> str:
    return 'occupied' if partner.skip_reason(key) == 'occupied' else 'player_overlap'


def _drop_cancelled_followup_controls(wanted: list[str], origins: dict[str, str] | None,
                                      button: str | None) -> tuple[list[str], dict[str, str] | None]:
    if origins is None:
        return [], None
    updated_origins = dict(origins)
    kept: list[str] = []
    for key in wanted:
        source = updated_origins.get(key)
        if source == 'chunk':
            updated_origins.pop(key, None)
            continue
        if source == 'shared':
            updated_origins[key] = 'button' if key == button else 'keys'
        kept.append(key)
    return kept, updated_origins


def record_dispatch(writer: DriveScheduler, key, down=False, dx=0, dy=0, origin=None, *,
                    reflex=None, requested_reflex=None):
    writer.feedback.record(key, down, dx, dy)
    now = writer.clock()
    ms = round((now - writer.origin) * 1000)
    if key:
        reaction_reflex = requested_reflex if (down and requested_reflex is not None) else reflex
        writer.reactions.record_edge(key, down, now, origin=origin, reflex=reaction_reflex, press_ms=ms)
        if down and reflex is not None and reflex.reason == 'stillness' and reflex.event and origin == 'reflex:stillness':
            writer.travel.record_reflex_edge(reflex.event, 'press', key, now)
        if down and writer._policy_timing is not None:
            reflex_policy = None
            if reflex is not None:
                ev_policy = reflex.event.get('policy') if isinstance(reflex.event, dict) else None
                reflex_policy = ev_policy if isinstance(ev_policy, int) else reflex.generation
            is_base_chunk = bool(
                reflex is None and origin in ('chunk', 'shared')
                and writer.chunks.reflex is None
                and writer._policy_chunk_state is not None
                and writer.chunks.base is writer._policy_chunk_state
            )
            writer._policy_timing.record_press(
                ms, key, origin, reflex_policy=reflex_policy, is_base_chunk=is_base_chunk,
            )
            if is_base_chunk and writer.detector is not None:
                settle = getattr(writer.detector, 'settle_prompt_gate', None)
                if callable(settle):
                    settle(writer.generation)
    if writer.partner:
        writer.partner.actor.record(ms, key, down, dx=dx, dy=dy)
    writer.inputs.dispatched(Edge(ms, writer.generation - 1, key, down, dx, dy), ms, tuple(sorted(writer.down)))
    if writer.short:
        writer.short.record(ms, writer.generation, key, down, dx, dy, reflex, origin)
    if key:
        writer.publish_evidence(ms, reflex=reflex or requested_reflex)


def transfer_hold(writer: DriveScheduler, key):
    """Relinquish an active synthetic hold to the physical player without sending a false physical release."""
    writer.device.relinquish_reflex(key)
    writer.down.remove(key)
    _, participant = writer.chunks.pop_hold_owner(key)
    ms = round((writer.clock()-writer.origin)*1000)
    writer.partner.transfer(key, ms)
    cancelled_followup = None
    if participant is not None:
        if writer.chunks.record_yield(key, 'transferred_to_player', reflex=participant):
            if participant.reason == 'stillness' and participant.event:
                writer.travel.record_reflex_edge(
                    participant.event, 'yielded', key, writer.clock(), reason='transferred_to_player',
                )
        cancelled_followup = writer.chunks.cancel_unstarted_followup(
            participant, reason='transferred_to_player',
        )
    if writer.short:
        writer.short.record(ms, writer.generation, key, False, 0, 0, None, transferred=True)
    writer.inputs.relinquish(tuple(sorted(writer.down)))
    writer.feedback.record(key, False, 0, 0)
    writer.reactions.record_edge(key, False, writer.clock(), origin='transferred', reflex=None)
    if participant is not None:
        writer.publish_evidence(ms, reflex=participant)
    if cancelled_followup is not None:
        writer.publish_evidence(ms, reflex=cancelled_followup)
    return participant


def _unstarted_followup_parent_holds(writer: DriveScheduler) -> list[str]:
    active = writer.chunks.reflex
    if (writer.partner is None or active is None or active.reason != 'after_clear'
            or active.parent_reflex is None or active.has_dispatched_press):
        return []
    parent = active.parent_reflex
    return [key for key in sorted(writer.down) if writer.chunks.hold_owner(key)[1] is parent]


def _transfer_owned_parent_holds(writer: DriveScheduler, held: frozenset[str]) -> frozenset[str]:
    candidates = _unstarted_followup_parent_holds(writer)
    if not candidates or writer.partner is None:
        return frozenset()
    transferred_physical: list[str] = []
    for key in candidates:
        physical = writer.partner.owned_physical(key, held)
        if physical is not None:
            transfer_hold(writer, key)
            transferred_physical.append(physical)
    return frozenset(transferred_physical)


def prepare_unstarted_followup_holds(writer: DriveScheduler) -> tuple[frozenset[str], bool]:
    """Transfer parent holds already owned by the player; defer planning if a late handoff is still possible."""
    candidates = _unstarted_followup_parent_holds(writer)
    if not candidates or writer.partner is None:
        return frozenset(), False
    _, held = writer.partner.player.shared_state()
    transferred = _transfer_owned_parent_holds(writer, held)
    return transferred, not transferred


def _apply_unavailable(writer: DriveScheduler, wanted, now: float, signal) -> list[str]:
    unavailable = (writer.short.unavailable(writer.control_epoch, now, LIVE_EDGE_MAX_AGE) if writer.short
                   else frozenset(key for r in signal.match.resources for key in r.unavailable))
    blocked = unavailable.intersection(wanted)
    if blocked != writer.blocked_controls:
        writer.blocked_controls = blocked
        if blocked:
            writer.suppressed.append(dict(frame=signal.seq, policy=writer.generation,
                                          controls=sorted(blocked), resources=[
                                              r.index for r in signal.match.resources if blocked.intersection(r.unavailable)]))
            writer.suppressed = writer.suppressed[-80:]
    if blocked:
        writer._blocked_since_review.update(blocked)
        return [key for key in wanted if key not in blocked]
    return list(wanted)


def _expire_overdue_reflex(
    writer: DriveScheduler,
    active,
    at: float,
    wanted: list[str],
    origins: dict[str, str] | None,
    button: str | None,
) -> tuple[bool, list[str], dict[str, str] | None]:
    """Retire an active reflex whose first primary press missed its deadline, releasing reflex-only holds."""
    if active is None or not active.past_first_press_deadline(at):
        return False, wanted, origins
    expired = writer.chunks.expire_overdue_reflex(at)
    if expired is None:
        return False, wanted, origins
    kept, updated_origins = _drop_cancelled_followup_controls(wanted, origins, button)
    for held_key in sorted(writer.down):
        if held_key in kept:
            continue
        owner, _ = writer.chunks.hold_owner(held_key)
        if owner is expired:
            end_hold(writer, held_key)
    writer.publish_evidence(writer._now_ms(), reflex=expired)
    return True, kept, updated_origins


def _check_overdue_reflex_key(
    writer: DriveScheduler,
    active,
    key: str,
    at: float,
    wanted: list[str],
    origins: dict[str, str] | None,
    button: str | None,
) -> tuple[object, list[str], dict[str, str] | None]:
    """Enforce first-press deadline for a reflex-requested key immediately before device dispatch."""
    if active is None or not _reflex_requested(active, key, origins) or not active.beat0_expired(at):
        return active, wanted, origins
    expired, wanted, origins = _expire_overdue_reflex(writer, active, at, wanted, origins, button)
    if expired:
        return None, wanted, origins
    if not active.is_beat0_key(key):
        return active, wanted, origins
    if origins is None:
        return active, [k for k in wanted if k != key], None
    updated_origins = dict(origins)
    source = updated_origins.get(key)
    if source == 'chunk':
        updated_origins.pop(key, None)
        return active, [k for k in wanted if k != key], updated_origins
    if source == 'shared':
        updated_origins[key] = 'button' if key == button else 'keys'
    return active, wanted, updated_origins


def end_hold(writer: DriveScheduler, key):
    if writer.partner and writer.partner.player_owns(key):
        return transfer_hold(writer, key)
    writer.device.reflex_edge(key, False)
    writer.down.remove(key)
    owner, _ = writer.chunks.pop_hold_owner(key)
    record_dispatch(writer, key, False, reflex=owner)
    return None


def apply_controls(writer: DriveScheduler, wanted, d, button, now, signal, cancelled, origins=None, *,
                   transferred_held: frozenset[str] = frozenset(), plan_controls=None) -> bool:
    """False skips the rest of this tick when an input precondition has changed."""
    blocked_by_partner: list[tuple[str, str]] = []
    filter_at = now
    if plan_controls is not None and writer.partner is not None:
        def resolve_wanted(live_held: frozenset[str]) -> tuple[list[str], frozenset[str]]:
            nonlocal wanted, d, button, origins
            late_transferred = _transfer_owned_parent_holds(writer, live_held)
            planned_wanted, origins, button, d = plan_controls()
            wanted = _apply_unavailable(writer, planned_wanted, now, signal)
            return wanted, late_transferred

        permitted = writer.partner.filter(
            writer.generation, (), writer.directions, round((now-writer.origin)*1000),
            transferred_held=transferred_held, resolve_wanted=resolve_wanted,
        )
        filter_at = writer.clock()
        active = writer.chunks.reflex
        if active:
            blocked_by_partner = [
                (key, _partner_yield_reason(writer.partner, key)) for key in wanted
                if key not in permitted and _reflex_requested(active, key, origins)
            ]
        wanted = permitted
    else:
        if plan_controls is not None:
            wanted, origins, button, d = plan_controls()
        wanted = _apply_unavailable(writer, wanted, now, signal)
        active = writer.chunks.reflex
        if writer.partner:
            permitted = writer.partner.filter(writer.generation, wanted, writer.directions,
                                              round((now-writer.origin)*1000),
                                              transferred_held=transferred_held)
            filter_at = writer.clock()
            if active:
                blocked_by_partner = [
                    (key, _partner_yield_reason(writer.partner, key)) for key in wanted
                    if key not in permitted and _reflex_requested(active, key, origins)
                ]
            wanted = permitted
    # Preserve the Actor's chord order even if the generic control set was sorted.
    if active and active.reason == 'timed_guard' and active.event:
        companion = active.event.get('companion')
        if companion in wanted:
            wanted = [companion, *(key for key in wanted if key != companion)]
    deferred_partner_yields: list[tuple[str, str]] = []
    if active is not None and blocked_by_partner:
        unstarted_followup = active.parent_reflex is not None and not active.has_dispatched_press
        for key, reason in blocked_by_partner:
            if unstarted_followup or (key in writer.down and writer.chunks.hold_owner(key)[1] is active):
                deferred_partner_yields.append((key, reason))
            elif writer.chunks.record_yield(key, reason, reflex=active, at=filter_at):
                if active.reason == 'stillness' and active.event:
                    writer.travel.record_reflex_edge(active.event, 'yielded', key, filter_at, reason=reason)
    if active is not None:
        expired, wanted, origins = _expire_overdue_reflex(writer, active, writer.clock(), wanted, origins, button)
        if expired:
            active = None
            deferred_partner_yields = []
    # A precision guard requires a fresh key-down rising edge; if already held,
    # release for one writer tick (8ms) so the game registers UP -> DOWN.
    if active and active.retrigger:
        already_down = active.retrigger.intersection(wanted).intersection(writer.down)
        if already_down:
            for key in sorted(already_down):
                end_hold(writer, key)
                active.retrigger.discard(key)
            wanted = [key for key in wanted if key not in already_down]
        active.retrigger.difference_update(set(wanted).difference(writer.down))
    transferred_participants = {}
    for key in sorted(writer.down.difference(wanted)):
        participant = end_hold(writer, key)
        if participant is not None:
            transferred_participants[key] = participant
    if active is not None and writer.chunks.reflex is not active:
        active = writer.chunks.reflex
        deferred_partner_yields = []
        wanted, origins = _drop_cancelled_followup_controls(wanted, origins, button)
        for key in sorted(writer.down.difference(wanted)):
            end_hold(writer, key)
    for key, reason in deferred_partner_yields:
        if active is not None and transferred_participants.get(key) is not active:
            if writer.chunks.record_yield(key, reason, reflex=active, at=filter_at):
                if active.reason == 'stillness' and active.event:
                    writer.travel.record_reflex_edge(active.event, 'yielded', key, filter_at, reason=reason)
    if active is not None:
        expired, wanted, origins = _expire_overdue_reflex(writer, active, writer.clock(), wanted, origins, button)
        if expired:
            active = None
    for key in list(wanted):
        if key not in wanted:
            continue
        if key in writer.down:
            if (active is not None and active.reason == 'stillness' and active.event
                    and _reflex_requested(active, key, origins)):
                owner, participant = writer.chunks.hold_owner(key)
                if participant is not active:
                    raw_origin = origins[key] if origins is not None else 'chunk'
                    reflex_owner = active if raw_origin == 'chunk' else owner
                    writer.chunks.set_hold_owner(key, reflex_owner, participant=active)
                    writer.travel.record_reflex_edge(active.event, 'continued', key, now)
            continue
        active, wanted, origins = _check_overdue_reflex_key(
            writer, active, key, writer.clock(), wanted, origins, button,
        )
        if key not in wanted:
            continue
        if not writer.device.verify_reflex(key, writer.scope.area, 'none'):
            if writer.partner:
                now_refused = writer.clock()
                writer.partner.occupied(key, round((now_refused - writer.origin) * 1000), 'occupied')
                if _reflex_requested(active, key, origins):
                    if writer.chunks.record_yield(key, 'occupied', reflex=active, at=now_refused):
                        if active and active.reason == 'stillness' and active.event:
                            writer.travel.record_reflex_edge(active.event, 'yielded', key, now_refused, reason='occupied')
                    expired, wanted, origins = _expire_overdue_reflex(
                        writer, active, now_refused, wanted, origins, button,
                    )
                    if expired:
                        active = None
                continue
            writer.stop_reason = 'control_conflict'
            return False
        if cancelled():
            writer.stop_reason = 'cancelled'
            return False
        now_edge = writer.clock()
        active, wanted, origins = _check_overdue_reflex_key(
            writer, active, key, now_edge, wanted, origins, button,
        )
        if key not in wanted:
            if now_edge - signal.captured > LIVE_EDGE_MAX_AGE:
                return False
            continue
        if now_edge - signal.captured > LIVE_EDGE_MAX_AGE:
            return False
        try:
            writer.device.reflex_edge(key, True)
        except ControlBusy:
            if not writer.partner:
                raise
            now_busy = writer.clock()
            writer.partner.occupied(key, round((now_busy - writer.origin) * 1000), 'occupied')
            if _reflex_requested(active, key, origins):
                if writer.chunks.record_yield(key, 'occupied', reflex=active, at=now_edge):
                    if active and active.reason == 'stillness' and active.event:
                        writer.travel.record_reflex_edge(active.event, 'yielded', key, now_busy, reason='occupied')
                expired, wanted, origins = _expire_overdue_reflex(
                    writer, active, now_busy, wanted, origins, button,
                )
                if expired:
                    active = None
            continue
        writer.down.add(key)
        raw_origin = origins[key] if origins is not None else 'chunk'
        reflex_owner = active if (active is not None and raw_origin == 'chunk') else None
        requested_reflex = active if _reflex_requested(active, key, origins) else None
        origin = f'reflex:{active.reason}' if reflex_owner is not None else raw_origin
        writer.chunks.set_hold_owner(key, reflex_owner, participant=requested_reflex)
        record_dispatch(writer, key, True, origin=origin, reflex=reflex_owner, requested_reflex=requested_reflex)
        if key == button:
            writer.pulses += 1
            writer.release_at = now + d.hold_ms / 1000.0
            writer.next_press = now + d.interval_ms / 1000.0
    if active is not None:
        expired, wanted, origins = _expire_overdue_reflex(writer, active, writer.clock(), wanted, origins, button)
        if expired:
            active = None
    return True
