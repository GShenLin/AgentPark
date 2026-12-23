"""Pure interval kinematics and input-origin attribution for visual breadcrumb trails."""
from __future__ import annotations

from typing import Literal

COMBAT_REFLEX_ORIGINS = frozenset({
    'reflex:timed_guard',
    'reflex:confirmed_loss',
    'reflex:visual_trial',
    'reflex:intercept',
    'reflex:after_clear',
    'reflex:learned_state',
    'reflex:hit_reflex',
    'reflex:threat_reflex',
    'reflex:no_depletion',
})


def is_combat_reflex_origin(origin: str | None) -> bool:
    """Return True only for explicit combat-reaction origins (never inferred from control names)."""
    if not origin:
        return False
    return origin in COMBAT_REFLEX_ORIGINS or origin.startswith('reflex:cue:')


def summarize_interval(
    start_ms: int,
    end_ms: int,
    edges,
    player_trace,
) -> tuple[list[tuple[str, int]], int, bool, Literal['agent', 'player', 'mixed']]:
    """Summarize factual navigation holds and camera yaw over [start_ms, end_ms).

    Instantaneous events (move_relative, player pointer motion) use half-open
    [start_ms, end_ms) so adjacent steps never double-count boundary timestamps.
    Held keys retain exact physical overlap inside [start_ms, end_ms], while
    explicit combat-only reflex holds (including cross-step and transferred
    releases of those holds) are excluded from navigation evidence and hints.
    """
    if end_ms <= start_ms:
        return [], 0, False, 'agent'

    agent_keys: dict[str, int] = {}
    held_since: dict[str, int] = {}
    ignored_held: set[str] = set()
    seen_keys: set[str] = set()
    yaw_dx = 0

    for e in edges:
        if e.ms > end_ms:
            break
        origin = getattr(e, 'origin', None)
        combat_origin = is_combat_reflex_origin(origin)
        if e.key == 'move_relative':
            if start_ms <= e.ms < end_ms and not combat_origin:
                yaw_dx += int(e.dx)
            continue
        prior_seen = e.key in seen_keys
        seen_keys.add(e.key)
        if e.ms < start_ms:
            if e.down:
                if combat_origin:
                    if e.key not in held_since:
                        ignored_held.add(e.key)
                else:
                    ignored_held.discard(e.key)
                    held_since[e.key] = start_ms
            else:
                ignored_held.discard(e.key)
                held_since.pop(e.key, None)
            continue
        if e.down:
            if combat_origin:
                if e.key not in held_since:
                    ignored_held.add(e.key)
            else:
                ignored_held.discard(e.key)
                held_since.setdefault(e.key, e.ms)
        else:
            if e.key in ignored_held:
                ignored_held.discard(e.key)
            elif e.key in held_since:
                t0 = held_since.pop(e.key)
                dur = e.ms - t0
                if dur > 0:
                    agent_keys[e.key] = agent_keys.get(e.key, 0) + dur
            elif not prior_seen and not combat_origin and origin != 'transferred':
                dur = e.ms - start_ms
                if dur > 0:
                    agent_keys[e.key] = agent_keys.get(e.key, 0) + dur

    for k, t0 in held_since.items():
        dur = end_ms - t0
        if dur > 0:
            agent_keys[k] = agent_keys.get(k, 0) + dur

    player_keys: dict[str, int] = {}
    pointer_turned = False
    if player_trace is not None:
        window = player_trace.window(start_ms, end_ms, limit=64)
        if isinstance(window, dict):
            pm = window.get('pointer_motion_ms')
            if isinstance(pm, (list, tuple)):
                pointer_turned = any(start_ms <= int(t) < end_ms for t in pm)
            elif pm:
                pointer_turned = True
            for item in window.get('actions') or ():
                ctrl = item.get('control')
                dur = int(item.get('duration_ms') or 0)
                if ctrl and dur > 0:
                    player_keys[ctrl] = player_keys.get(ctrl, 0) + dur

    has_agent = bool(agent_keys) or abs(yaw_dx) >= 40
    has_player = bool(player_keys) or pointer_turned
    if has_player and has_agent:
        source: Literal['agent', 'player', 'mixed'] = 'mixed'
        merged = {**player_keys, **{k: max(player_keys.get(k, 0), v) for k, v in agent_keys.items()}}
    else:
        source, merged = ('player', player_keys) if has_player else ('agent', agent_keys)
    top = sorted(((k, int(v)) for k, v in merged.items() if v >= 40), key=lambda kv: -kv[1])[:6]
    return top, yaw_dx, pointer_turned, source
