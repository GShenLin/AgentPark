"""Local evidence for an actor-selected detour on the current review."""
from __future__ import annotations

from ..realtime.combat_observation import explicit_combat_intent


def repeated_obstruction(intervals) -> tuple[str, ...]:
    """Two successive stopped policies, no intervening steering or player input."""
    if len(intervals) < 2:
        return ()
    previous, current = intervals[-2], intervals[-1]
    if not current['same_background'] or current['dx'] or current['dy']:
        return ()
    stops = []
    for row in (previous, current):
        if (not row['stillness'] or row['active_stillness_reflex'] or row['player_assisted']
                or row['withheld'] or row['interrupted'] or row['stillness_reflex']):
            return ()
        event = row['stillness'][-1]
        if (event.get('state') not in ('stopped', 'skipped_unchanged_hold')
                or event.get('yielded') or event.get('no_reported_actor_input')
                or event.get('stillness_yaw') or event.get('policy') is None
                or not event['keys'] or not set(event['keys']).issubset(row['controls'])):
            return ()
        stops.append(event)
    first, last = stops
    if last['policy'] != first['policy'] + 1 or set(first['keys']) != set(last['keys']):
        return ()
    return tuple(sorted(last['keys']))


def local_detour_applies(blocked, decision, drive, directions) -> bool:
    """Only a directional alternate chosen for this exact blocked approach."""
    alternate = decision.if_obstructed
    if not blocked or not alternate or not drive.travel or drive.view != 'pan':
        return False
    if (explicit_combat_intent(drive, decision=decision) or drive.turn_end_ms
            or drive.chunk_prompt or drive.watch or drive.icon_watch
            or sorted(drive.keys) != list(blocked)):
        return False
    controls = alternate.controls_used()
    return controls <= directions.keys and bool(controls.difference(blocked))
