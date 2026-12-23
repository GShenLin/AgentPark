"""Per-frame actual held/released/unknown key evidence from full retained clip edges."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Sequence

from .input_audit import _pair
from .recording_types import Clip

FRAME_INPUT_UNITS = (
    'Per-displayed-frame actual key state from ALL retained clip edges (never limited by the 40/100 inputs cap). '
    'status is Actor key certainty at frame ms: held (confirmed down<ms<up), released (confirmed no Actor key held), '
    'or unknown (incomplete/ambiguous: see unknown_reasons and uncertain). '
    'policy is only the active plan slot, inherited holds end when released, and camera_pan marks an exact '
    'move_relative impulse at frame ms (camera motion only) — never infer a held key from policy, plan, '
    'inherited holds, or camera motion.'
)


def _player_state_at(data: dict | None, ms: int):
    """Evaluate confirmed player-held keys, uncertainty, and latest prior player activity at ms."""
    held: set[str] = set()
    uncertain: dict[str, set[str]] = defaultdict(set)
    issues: set[str] = set()
    complete = False
    latest_activity_before: int | None = None
    if not data:
        return held, uncertain, issues, complete, latest_activity_before
    from_ms = data.get('from_ms', ms)
    through_ms = data.get('through_ms', -1)
    incomplete = bool(data.get('incomplete')) or bool(data.get('omitted')) or from_ms > ms or through_ms < ms
    if incomplete:
        issues.add('player_incomplete')
    else:
        complete = True
    for action in data.get('actions', ()):
        ctrl = action['control']
        start = action['at_ms']
        dur = action['duration_ms']
        end = start + dur
        # continued=True is only valid when the span enters from_ms; later starts cannot claim pre-window continuity.
        continued = bool(action.get('continued')) and start <= from_ms
        held_end = bool(action.get('held'))
        if dur < 0:
            uncertain[ctrl].add('ambiguous_duration')
        elif (ms == start and not continued) or (ms == end and not held_end):
            uncertain[ctrl].add('same_ms_edge')
        elif (start < ms or (start == ms and continued)) and (ms < end or (ms == end and held_end)):
            held.add(ctrl)
        if dur >= 0:
            if start < ms:
                activity = end if end < ms else ms
                if latest_activity_before is None or activity > latest_activity_before:
                    latest_activity_before = activity
            elif continued and start == ms:
                latest_activity_before = ms
    held.difference_update(uncertain)
    return held, uncertain, issues, complete, latest_activity_before


def _transfer_accounted_by_player(
    data: dict | None,
    key: str,
    transfer_ms: int,
    ms: int,
    player_uncertain: dict[str, set[str]],
    player_complete: bool,
) -> bool:
    """True only when a complete player journal covering transfer_ms proves ownership through ms or clean release."""
    if not data or not player_complete:
        return False
    from_ms = data.get('from_ms', transfer_ms)
    if from_ms > transfer_ms or data.get('through_ms', -1) < ms:
        return False
    for action in data.get('actions', ()):
        if action['control'] != key:
            continue
        dur = action['duration_ms']
        if dur < 0:
            continue
        start = action['at_ms']
        end = start + dur
        held_end = bool(action.get('held'))
        # The player span MUST actually cover transfer_ms (start <= transfer_ms < end, or held through transfer_ms).
        if start > transfer_ms or (end < transfer_ms) or (end == transfer_ms and not held_end):
            continue
        # Cleanly released strictly before ms.
        if end < ms and not held_end:
            return True
        # Still held at ms (and not same-ms ambiguous at ms).
        if (ms < end or (ms == end and held_end)) and key not in player_uncertain:
            return True
    return False


def find_next_press(clip: Clip, ms: int) -> tuple[str | None, int | None, list[str]]:
    """Find earliest strictly-after-ms Actor key press, preserving raw clip.inputs order on same-ms ties."""
    next_ms: int | None = None
    keys: list[str] = []
    for edge in clip.inputs:
        if edge.key == 'move_relative' or not edge.down or edge.ms <= ms:
            continue
        if next_ms is None or edge.ms < next_ms:
            next_ms = edge.ms
            keys = [edge.key]
        elif edge.ms == next_ms and edge.key not in keys:
            keys.append(edge.key)
    return (keys[0], next_ms, keys) if keys else (None, None, [])


def _prepare_key_windows(clip: Clip, held_before: Collection[str]) -> dict[str, list[dict]]:
    by_key: dict[str, list[dict]] = defaultdict(list)
    for w in _pair(clip):
        if w['key'] != 'move_relative':
            by_key[w['key']].append(dict(w))
    for windows_k in by_key.values():
        windows_k.sort(key=lambda w: (
            w['down'] if w['down'] is not None else w['up'],
            0 if w['down'] is not None else 1,
            w['up'] if w['up'] is not None else float('inf'),
        ))
    for key in sorted(set(held_before)):
        if key == 'move_relative':
            continue
        if key not in by_key:
            # Known held entering clip with zero in-clip edges: neither down nor up is observed in this clip.
            by_key[key] = [dict(key=key, down=None, up=None, uncertain=False)]
        elif by_key[key][0]['down'] is not None:
            # Known held entering clip, yet first in-clip edge is another press without an intervening release.
            first = by_key[key][0]
            first['uncertain'] = True
            by_key[key].insert(0, dict(key=key, down=None, up=first['down'], uncertain=True))
    return by_key


def frame_input_states(
    clip: Clip,
    samples: Sequence,
    *,
    held_before: Collection[str] = frozenset(),
) -> list[dict]:
    """Reconstruct per-frame actual key state from ALL retained clip edges without window-cap truncation."""
    if not samples:
        return []
    by_key = _prepare_key_windows(clip, held_before)
    camera_edge_ms = {e.ms for e in clip.inputs if e.key == 'move_relative'}
    has_held_before = any(k != 'move_relative' for k in held_before)

    rows: list[dict] = []
    for sample in samples:
        ms = sample.ms
        player_held, uncertain, frame_issues, player_complete, latest_player_before = _player_state_at(
            clip.player_actions, ms,
        )
        if clip.inputs_truncated:
            frame_issues.add('inputs_truncated')

        held_since: dict[str, int] = {}
        clean_releases: list[tuple[int, str]] = []
        transfers: list[tuple[int, str]] = []
        latest_actor_edge_before: int | None = None

        for key in sorted(by_key):
            key_issues: set[str] = set()
            is_held = False
            key_held_since: int | None = None
            last_clean_release: int | None = None
            active_transfer_ms: int | None = None
            prev_up: int | None = None

            for w in by_key[key]:
                d, u = w['down'], w['up']
                is_dup = bool(w.get('uncertain'))
                is_xfer = w.get('end_reason') == 'transferred_to_player'

                if d is not None and d < ms and (latest_actor_edge_before is None or d > latest_actor_edge_before):
                    latest_actor_edge_before = d
                if u is not None and u < ms and (latest_actor_edge_before is None or u > latest_actor_edge_before):
                    latest_actor_edge_before = u

                if d is None and u is None:
                    key_issues.update(('missing_down', 'missing_up'))
                    continue

                if d is None:
                    if ms == u:
                        key_issues.update(('same_ms_edge', 'missing_down'))
                        if is_dup:
                            key_issues.add('duplicate_down')
                        if is_xfer:
                            key_issues.add('transferred_to_player')
                    elif ms < u and (prev_up is None or ms > prev_up):
                        key_issues.add('missing_down')
                        if is_dup:
                            key_issues.add('duplicate_down')
                    elif ms > u:
                        if is_xfer:
                            last_clean_release = None
                            active_transfer_ms = u
                        elif not is_dup:
                            last_clean_release = u
                            active_transfer_ms = None
                    prev_up = u
                    continue

                if prev_up is not None and d < prev_up and ms >= d:
                    key_issues.add('ambiguous_duration')

                if u is None:
                    if ms < d:
                        pass
                    elif ms == d:
                        last_clean_release = None
                        key_issues.update(('same_ms_edge', 'missing_up'))
                        if is_dup:
                            key_issues.add('duplicate_down')
                    else:
                        last_clean_release = None
                        active_transfer_ms = None
                        key_issues.add('missing_up')
                        if is_dup:
                            key_issues.add('duplicate_down')
                    continue

                if d > u:
                    if ms >= u:
                        last_clean_release = None
                        key_issues.add('ambiguous_duration')
                        if ms == u or ms == d:
                            key_issues.add('same_ms_edge')
                    prev_up = max(d, u)
                    continue

                if ms < d:
                    pass
                elif d == u:
                    if ms == d:
                        last_clean_release = None
                        key_issues.update(('same_ms_edge', 'ambiguous_duration'))
                        if is_dup:
                            key_issues.add('duplicate_down')
                        if is_xfer:
                            key_issues.add('transferred_to_player')
                    else:
                        last_clean_release = None
                        if is_xfer:
                            active_transfer_ms = u
                        else:
                            last_clean_release = u
                            active_transfer_ms = None
                elif ms == d:
                    last_clean_release = None
                    key_issues.add('same_ms_edge')
                    if is_dup:
                        key_issues.add('duplicate_down')
                elif d < ms < u:
                    last_clean_release = None
                    active_transfer_ms = None
                    if is_dup:
                        key_issues.add('duplicate_down')
                    else:
                        is_held = True
                        key_held_since = d
                elif ms == u:
                    last_clean_release = None
                    key_issues.add('same_ms_edge')
                    if is_dup:
                        key_issues.add('duplicate_down')
                    if is_xfer:
                        key_issues.add('transferred_to_player')
                else:
                    last_clean_release = None
                    if is_xfer:
                        active_transfer_ms = u
                    else:
                        last_clean_release = u
                        active_transfer_ms = None
                prev_up = u

            if active_transfer_ms is not None and not is_held and 'missing_up' not in key_issues:
                if _transfer_accounted_by_player(
                    clip.player_actions, key, active_transfer_ms, ms, uncertain, player_complete,
                ):
                    transfers.append((active_transfer_ms, key))
                else:
                    key_issues.add('transferred_to_player')

            if key_issues:
                uncertain[key].update(key_issues)
            elif is_held and key_held_since is not None:
                held_since[key] = key_held_since
            elif last_clean_release is not None:
                clean_releases.append((last_clean_release, key))

        held = sorted(held_since)
        uncertain_map = {k: sorted(reasons) for k, reasons in sorted(uncertain.items()) if reasons}
        unknown_reasons = sorted(frame_issues | {r for rs in uncertain_map.values() for r in rs})
        status = 'unknown' if unknown_reasons else ('held' if held else 'released')

        row: dict = dict(
            frame=sample.frame,
            ms=ms,
            segment=sample.segment,
            policy=sample.policy,
            status=status,
            held=held,
        )
        if held:
            row['held_since'] = {k: held_since[k] for k in held}
        else:
            # Never skip over a later Actor press/transfer to report an earlier key's release or idle_ms.
            if clean_releases:
                latest_clean = max(t for t, _ in clean_releases)
                if latest_actor_edge_before is None or latest_clean >= latest_actor_edge_before:
                    top_releases = sorted(clean_releases, key=lambda item: (-item[0], item[1]))[:4]
                    top_releases.sort(key=lambda item: (item[0], item[1]))
                    row['last_release_ms'] = latest_clean
                    row['recent_releases'] = [[k, t] for t, k in top_releases]
                    player_crossed = latest_player_before is not None and latest_player_before > latest_clean
                    if status == 'released' and not player_held and not player_crossed:
                        row['idle_ms'] = ms - latest_clean
            if transfers:
                transfers.sort(key=lambda item: (item[0], item[1]))
                row['transferred'] = [[k, t] for t, k in transfers]
            next_key, next_ms, next_keys = find_next_press(clip, ms)
            if next_ms is not None:
                row['next_press'] = next_key
                row['next_press_ms'] = next_ms
                if len(next_keys) > 1:
                    row['next_press_keys'] = next_keys
        if player_held:
            row['player_held'] = sorted(player_held)
        if ms in camera_edge_ms:
            row['camera_pan'] = True
        if uncertain_map:
            row['uncertain'] = uncertain_map
        if unknown_reasons:
            row['unknown_reasons'] = unknown_reasons
        if status == 'released' and not held and not row.get('recent_releases') and not row.get('transferred'):
            if latest_actor_edge_before is not None or has_held_before:
                row['prior_actor_activity'] = True
        rows.append(row)
    return rows


def format_frame_input_label(row: dict) -> str:
    """Compact per-image suffix distinguishing actual held, released, unknown, player hold, and camera pan."""
    status = row['status']
    held = row['held']
    held_since = row.get('held_since', {})
    held_spec = ','.join(f'{k}@{held_since[k]}' if k in held_since else k for k in held)
    extras: list[str] = []
    if status == 'held':
        head = f'actor_keys=held[{held_spec}]'
    elif status == 'released':
        head = 'actor_keys=released'
        extras.append('none held')
    else:
        tags: list[str] = []
        uncertain = row.get('uncertain', {})
        by_reason: dict[str, list[str]] = defaultdict(list)
        for key, reasons in uncertain.items():
            for reason in reasons:
                by_reason[reason].append(key)
        for reason in row.get('unknown_reasons', ()):
            keys = by_reason.get(reason)
            tags.append(f'{reason}:{",".join(keys)}' if keys else reason)
        head = f'actor_keys=unknown[{";".join(tags)}]'
        extras.append(f'observed_held=[{held_spec}]')

    if not held:
        recent = row.get('recent_releases')
        transferred = row.get('transferred')
        if recent:
            extras.append('last_up=' + ','.join(f'{k}@{t}' for k, t in recent))
            if 'idle_ms' in row:
                extras.append(f"idle={row['idle_ms']}ms")
        if transferred:
            extras.append('transferred=' + ','.join(f'{k}@{t}' for k, t in transferred))
        if status == 'released' and not recent and not transferred and not row.get('prior_actor_activity'):
            extras.append('no_prior_press')
        if 'next_press' in row:
            next_spec = '+'.join(row['next_press_keys']) if len(row.get('next_press_keys', ())) > 1 else row['next_press']
            extras.append(f"next={next_spec}@{row['next_press_ms']}")
    if row.get('player_held'):
        extras.append(f"player_held=[{','.join(row['player_held'])}]")
    if row.get('camera_pan'):
        if status == 'released' and not held and not row.get('player_held'):
            extras.append('camera_pan_only')
        else:
            extras.append('camera_pan')
    return f'{head} ({"; ".join(extras)})' if extras else head
