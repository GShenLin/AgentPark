"""Compact live-navigation context and consecutive non-progress summarization for ProgressLedger."""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from .limitation_memory import LimitationKey

NON_PROGRESS_EFFECTS = frozenset({'unchanged', 'view_only', 'obstructed'})
MAX_NON_PROGRESS_GROUPS = 8
MAX_GROUP_INDICES = 4


def _classify_interval(event: dict) -> tuple[str, tuple[str, ...], bool, tuple[int, int] | None]:
    raw = tuple(event.get('controls') or ())
    controls = tuple(sorted(set(raw)))
    has_control_active = any(control != 'move_relative' for control in controls)
    rel = event.get('relative_counts')
    rel_pair = (int(rel[0]), int(rel[1])) if rel and (rel[0] or rel[1]) else None
    has_camera_cmd = ('move_relative' in controls) or (rel_pair is not None) or bool(event.get('delayed_turn'))
    if has_control_active:
        kind = 'control_active'
    elif has_camera_cmd:
        kind = 'camera_only'
    else:
        kind = 'observe_only'
    return kind, controls, has_camera_cmd, rel_pair


def _settled_inputs_and_verified_after(
    history: Sequence[dict],
    verified_inputs: Collection[int] | None,
    last_verified_index: int | None,
) -> tuple[set[int], int | None]:
    settled = set(verified_inputs or ())
    verified_after = last_verified_index
    for event in history:
        if event.get('credited'):
            after = event['after']
            verified_after = after if verified_after is None else max(verified_after, after)
        effect = event.get('effect')
        if (event.get('credited')
                or event.get('observed_passage')
                or event.get('player_assisted')
                or event.get('player_actions')
                or event.get('measuring')
                or event.get('discontinuity')
                or (effect not in NON_PROGRESS_EFFECTS and effect != 'uncertain')):
            input_at = event.get('input_at')
            if input_at is not None:
                settled.add(input_at)
    return settled, verified_after


def summarize_non_progress(
    history: Sequence[dict],
    *,
    streak_floor: int = 0,
    last_depletion_ms: int | None = None,
    verified_inputs: Collection[int] | None = None,
    last_verified_index: int | None = None,
) -> dict | None:
    """Summarize the trailing contiguous live non-progress streak without relying on node IDs."""
    settled_inputs, verified_after = _settled_inputs_and_verified_after(
        history, verified_inputs, last_verified_index,
    )
    streak_rev: list[dict] = []
    later: dict | None = None
    for event in reversed(history):
        input_at = event.get('input_at', event['after'])
        observed_ms = event.get('observed_ms', -1)
        action_ms = event.get('input_ms', observed_ms)
        if (not event.get('live')
                or event['after'] <= streak_floor
                or input_at <= streak_floor
                or event['before'] < streak_floor
                or (verified_after is not None and event['before'] < verified_after)
                or input_at in settled_inputs
                or (last_depletion_ms is not None
                    and (observed_ms <= last_depletion_ms or action_ms <= last_depletion_ms))
                or event.get('credited')
                or event.get('measuring')
                or event.get('player_assisted')
                or event.get('player_actions')
                or event.get('discontinuity')
                or event.get('observed_passage')
                or event.get('effect') not in NON_PROGRESS_EFFECTS):
            break
        if later is not None and event['after'] != later['before']:
            if (event['before'] == later['before']
                    and event.get('input_at') == later.get('input_at')
                    and event['after'] < later['after']):
                continue
            break
        streak_rev.append(event)
        later = event
    if not streak_rev:
        return None
    streak = list(reversed(streak_rev))
    effects: dict[str, int] = {}
    control_active = camera_only = observe_only = 0
    view_only = camera_turns = 0
    last_view_only_at: int | None = None
    last_camera_turn_at: int | None = None
    sum_dx = sum_dy = 0
    has_mouse_counts = False
    groups: dict[tuple[str, tuple[str, ...], str], list[int]] = {}
    for event in streak:
        effect = event['effect']
        effects[effect] = effects.get(effect, 0) + 1
        kind, controls, has_camera_cmd, rel_pair = _classify_interval(event)
        if kind == 'control_active':
            control_active += 1
        elif kind == 'camera_only':
            camera_only += 1
        else:
            observe_only += 1
        if effect == 'view_only':
            view_only += 1
            last_view_only_at = event['after']
        if has_camera_cmd:
            camera_turns += 1
            last_camera_turn_at = event['after']
        if rel_pair is not None:
            sum_dx += rel_pair[0]
            sum_dy += rel_pair[1]
            has_mouse_counts = True
        groups.setdefault((kind, controls, effect), []).append(event['after'])

    ordered = sorted(
        groups.items(),
        key=lambda item: (-item[1][-1], -len(item[1]), item[0][0], item[0][1], item[0][2]),
    )
    by_controls = [
        dict(
            controls=list(controls),
            kind=kind,
            effect=effect,
            intervals=len(indices),
            at=indices[-MAX_GROUP_INDICES:],
        )
        for (kind, controls, effect), indices in ordered[:MAX_NON_PROGRESS_GROUPS]
    ]
    view_changes: dict = dict(view_only=view_only, camera_turns=camera_turns)
    if last_view_only_at is not None:
        view_changes['last_view_only_at'] = last_view_only_at
    if last_camera_turn_at is not None:
        view_changes['last_camera_turn_at'] = last_camera_turn_at
    if has_mouse_counts:
        view_changes['mouse_dxy'] = [sum_dx, sum_dy]

    summary: dict = dict(
        intervals=len(streak),
        obs_range=[streak[0]['after'], streak[-1]['after']],
        control_active_intervals=control_active,
        camera_only_intervals=camera_only,
        observe_only_intervals=observe_only,
        effects=effects,
        view_changes=view_changes,
        by_controls=by_controls,
    )
    if control_active:
        summary['controls_basis'] = 'active_in_interval_including_holds'
    if len(ordered) > MAX_NON_PROGRESS_GROUPS:
        summary['omitted_groups'] = len(ordered) - MAX_NON_PROGRESS_GROUPS
    return summary


def build_context(
    *,
    history: Sequence[dict],
    prior_landmarks: dict[str, int],
    places: dict[str, int],
    return_landmark: str | None,
    return_pending: bool,
    turn_history: dict,
    limitations: Mapping[LimitationKey, dict],
    results: Sequence[dict],
    depletion: Sequence[dict],
    last_verified: dict | None,
    unproductive: int,
    streak_floor: int = 0,
) -> dict:
    """Assemble the compact ProgressLedger memory payload shared with live decisions and reviewer."""
    node = history[-1]['to_node'] if history else None
    attempts = [
        dict(controls=e['controls'], effect=e['effect'], at=e['after'])
        for e in history
        if e['from_node'] == node and not e['credited']
    ]
    # The complete evidence log remains available in report(). Only current navigation
    # evidence belongs in both model prompts. Avoid repeating timestamps and derived flags.
    transitions = [
        dict(
            after=e['after'],
            place=e['place'],
            effect=e['effect'],
            **({'goal_progress': e['goal_progress']} if e.get('goal_progress') else {}),
            **({'affected_subject': e['affected_subject']} if e.get('affected_subject') else {}),
            **({'credit_denied': e['credit_denied']} if e.get('credit_denied') else {}),
            evidence=e['evidence'],
            credited=e['credited'],
            **({'attribution': e['attribution']} if e.get('player_assisted') else {}),
        )
        for e in list(history)[-3:]
    ]
    # Desktop tasks often require a final comparison of all rows or panels.
    # A live navigation prompt only needs the recent objectives.
    confirmed = list(results[-6:]) if history and history[-1]['live'] else list(results)
    last_depletion_ms = depletion[-1]['observed_ms'] if depletion else None
    last_verified_index = last_verified['index'] if isinstance(last_verified, dict) else None
    non_progress = summarize_non_progress(
        history,
        streak_floor=streak_floor,
        last_depletion_ms=last_depletion_ms,
        last_verified_index=last_verified_index,
    )
    return dict(
        prior_landmarks=prior_landmarks,
        visited=list(places.items())[-12:],
        transitions=transitions,
        **(dict(return_landmark=return_landmark) if return_pending else {}),
        **turn_history,
        **(dict(earlier_limitations=list(limitations.values())[-3:],
                recheck='Historical comparison notes from the cited view only; do not assume still shown on the current frame, '
                        'that a control failed, or that observation difficulty/occlusion is an operation prerequisite. '
                        'Reassess against current visible evidence.')
           if limitations else {}),
        confirmed_results=confirmed,
        verified_depletion=list(depletion[-2:]),
        last_verified=last_verified,
        ineffective=unproductive,
        last_reviewed_node=node,
        unverified_exits=attempts[-4:],
        **(dict(recent_non_progress=non_progress) if non_progress else {}),
    )
