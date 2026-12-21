"""Native edge emission and attribution. Called only by the drive writer under its condition."""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..contracts import ControlBusy
from ..timed_input import Edge
from .drive_contracts import LIVE_EDGE_MAX_AGE

if TYPE_CHECKING:
    from .drive import DriveScheduler


def record_dispatch(writer: DriveScheduler, key, down=False, dx=0, dy=0, origin=None):
    writer.feedback.record(key, down, dx, dy)
    if key:
        writer.reactions.record_edge(key, down, writer.clock())
    ms = round((writer.clock() - writer.origin) * 1000)
    if writer.partner:
        writer.partner.actor.record(ms, key, down, dx=dx, dy=dy)
    writer.inputs.dispatched(Edge(ms, writer.generation - 1, key, down, dx, dy), ms, tuple(sorted(writer.down)))
    if writer.short:
        writer.short.record(ms, writer.generation, key, down, dx, dy, writer.chunks.reflex, origin)


def end_hold(writer: DriveScheduler, key):
    if writer.partner and writer.partner.player_owns(key):
        writer.device.relinquish_reflex(key)
        writer.down.remove(key)
        ms = round((writer.clock()-writer.origin)*1000)
        writer.partner.transfer(key, ms)
        writer.chunks.record_yield(key, 'transferred_to_player')
        if writer.short:
            writer.short.record(ms, writer.generation, key, False, 0, 0, None, transferred=True)
        writer.inputs.relinquish(tuple(sorted(writer.down)))
        writer.feedback.record(key, False, 0, 0)
        writer.reactions.record_edge(key, False, writer.clock())
        return
    writer.device.reflex_edge(key, False)
    writer.down.remove(key)
    record_dispatch(writer, key)


def apply_controls(writer: DriveScheduler, wanted, d, button, now, signal, cancelled, origins=None) -> bool:
    """False skips the rest of this tick when an input precondition has changed."""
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
        wanted = [key for key in wanted if key not in blocked]
    if writer.partner:
        permitted = writer.partner.filter(writer.generation, wanted, writer.directions,
                                          round((now-writer.origin)*1000))
        if writer.chunks.reflex:
            for key in wanted:
                if key not in permitted:
                    writer.chunks.record_yield(key, 'player_overlap')
        wanted = permitted
    # Preserve the Actor's chord order even if the generic control set was sorted.
    active = writer.chunks.reflex
    if active and active.reason == 'timed_guard' and active.event:
        companion = active.event.get('companion')
        if companion in wanted:
            wanted = [companion, *(key for key in wanted if key != companion)]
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
    for key in sorted(writer.down.difference(wanted)):
        end_hold(writer, key)
    for key in wanted:
        if key in writer.down:
            continue
        if not writer.device.verify_reflex(key, writer.scope.area, 'none'):
            if writer.partner:
                writer.partner.occupied(key, round((writer.clock()-writer.origin)*1000), 'occupied')
                writer.chunks.record_yield(key, 'occupied')
                continue
            writer.stop_reason = 'control_conflict'
            return False
        if cancelled():
            writer.stop_reason = 'cancelled'
            return False
        edge_age = writer.clock() - signal.captured
        if edge_age > LIVE_EDGE_MAX_AGE:
            return False
        try:
            writer.device.reflex_edge(key, True)
        except ControlBusy:
            if not writer.partner:
                raise
            writer.partner.occupied(key, round((writer.clock()-writer.origin)*1000), 'occupied')
            writer.chunks.record_yield(key, 'occupied')
            continue
        writer.down.add(key)
        origin = origins[key] if origins is not None else 'chunk'
        if active and origin == 'chunk':
            origin = f'reflex:{active.reason}'
        record_dispatch(writer, key, True, origin=origin)
        if key == button:
            writer.pulses += 1
            writer.release_at = now + d.hold_ms / 1000.0
            writer.next_press = now + d.interval_ms / 1000.0
    return True
